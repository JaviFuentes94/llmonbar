#!/usr/bin/env python3
"""
LLMonBar — per-query carbon & water footprint for LLM sessions.

Currently ships as a Claude Code plugin (statusline + Stop hook + /eco
slash command). The math layer is LLM-agnostic and the parser layer
(parsers/) is pluggable, so future host integrations — Cursor, VS Code
Copilot Chat, SDK logs — only need a new parser module.

Subcommands:
  statusline      read Claude Code statusline JSON on stdin, print one ambient line
  stop            Stop-hook handler: write session summary + append history log
  report          aggregate report across past sessions
  region          show / refresh detected AWS region for api.anthropic.com

Methodology sources (see README.md):
  - Yu et al., "How Hungry is AI?" arXiv:2505.09598v1 (May 2025) — per-model
    measured energy / water / carbon at 100-in / 300-out tokens.
  - Crewdle, "Carbon Accounting for LLM Inference" (2024) — J/token + CI
    formula used as a cross-check.

Environment knobs (all optional):
  LLMONBAR_EMOJI=0           disable emoji in statusline
  LLMONBAR_ANALOGIES=0       disable text analogies in stop/report
  LLMONBAR_LIVE_CIF=off|auto|electricitymaps|watttime
                               default 'auto'; falls back to static when
                               credentials or service are unavailable
  ELECTRICITYMAPS_API_KEY=...  enable ElectricityMaps live CIF
  WATTTIME_USERNAME=...        enable WattTime live CIF (US only; v0.3+)
  WATTTIME_PASSWORD=...

Numbers are best-effort estimates, not measurements. Treat ±30%.
"""

import json
import math
import os
import random
import socket
import sys
import time
import urllib.request
from pathlib import Path
from datetime import datetime, timezone

# Make the script's own directory importable so `from parsers.<format>
# import parse_transcript` works regardless of cwd or invocation style
# (Claude Code Stop hook, /eco shell command, unit tests via importlib).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from parsers.claude_code import parse_transcript  # noqa: E402

# ---------------------------------------------------------------------------
# DATA REFRESH (revisit at least quarterly; some sub-tables annually)
#
# Last refresh:  2026-05-21
# Next due:      2026-08-21
#
# To refresh:
#   1. TIER_OUTPUT_WH (quarterly) — re-read arXiv:2505.09598 (or successor,
#      e.g. arXiv:2507.11417 from vidur-energy authors) and pull updated
#      per-query energy figures from the short-prompt table
#      (100-in / 300-out). Recompute using:  E_out = E_paper / 310
#      (310 = 300 output + 100 input * INPUT_WH_FRACTION 0.10).
#   2. MODEL_TIER (quarterly) — add new model families launched since
#      last refresh; classify by nearest measured analogue.
#   3. REGION_DEFAULTS (annually) — refresh CIF against current EPA eGRID
#      and IEA tables; refresh PUE/WUE against AWS sustainability report.
#   4. EMBODIED_CO2_G_PER_WH (annually) — re-check GPU LCA literature
#      and vidur-energy's gpu_configs.py for updated manufacturing
#      emissions; recompute the coefficient for the dominant GPU type
#      Anthropic is plausibly running.
#   5. CARBON_MODES (annually) — re-check EPA / EEA / ICCT averages for
#      transport-mode emissions.
#   6. Sanity-check the whole pipeline via Crewdle's formula:
#      gCO2/USD = 1000 * tokens_per_USD * (J_per_token / 3.6e6) * PUE * CI
#   7. Bump LAST_REFRESH and NEXT_DUE.
# ---------------------------------------------------------------------------
LAST_REFRESH = "2026-05-21"
NEXT_DUE = "2026-08-21"

# Wh per output-token, calibrated so paper's 100-in/300-out figures reproduce.
TIER_OUTPUT_WH = {
    "nano":         0.000332,  # GPT-4.1 nano    (0.103 Wh / 310)
    "small":        0.000800,  # interpolated nano↔medium
    "medium":       0.001358,  # GPT-4o          (0.421 Wh / 310)
    "large":        0.002697,  # Claude-3.7 Sonnet (0.836 Wh / 310)
    "reasoning":    0.022665,  # o3              (7.026 Wh / 310)
    "reasoning_xl": 0.076823,  # DeepSeek-R1     (23.815 Wh / 310)
}
INPUT_WH_FRACTION = 0.10        # prefill is fast/parallel
CACHE_READ_WH_FRACTION = 0.10   # cache-read skips most prefill


def token_energy_shares(in_tok: int, out_tok: int, cache_read_tok: int = 0) -> dict:
    """Return the share of energy attributable to input vs output vs
    cache-read tokens, given the weights used in energy_wh.

    Returns a dict {"in": pct, "out": pct, "cache": pct} summing to ~1.0,
    or None when total tokens are zero.

    Note: this uses the tier-based weighting coefficients globally. For
    sessions using the perf-based formula (TTFT/TPS), the actual energy
    split may differ slightly, but the directional split (input-heavy vs
    output-heavy) is the same. The function is for *display* — it surfaces
    "where the impact came from" rather than altering any computed total.
    """
    w_in    = in_tok         * INPUT_WH_FRACTION
    w_out   = out_tok        * 1.0
    w_cache = cache_read_tok * INPUT_WH_FRACTION * CACHE_READ_WH_FRACTION
    total = w_in + w_out + w_cache
    if total <= 0:
        return None
    return {"in": w_in / total, "out": w_out / total, "cache": w_cache / total}


# ---------------------------------------------------------------------------
# Per-model performance data, sourced from artificialanalysis.ai.
# Used as a more precise per-model energy calculation when available,
# falling back to TIER_OUTPUT_WH for any model we don't have data for.
#
# This matches Carbonlog's "first-principles" framework for the models we
# have data on: inference_seconds = TTFT + output_tokens / TPS, multiplied
# by assumed system power (per tier) and divided by batch size.
#
# Source: https://artificialanalysis.ai/providers/anthropic (public page).
# Refresh quarterly with the rest of the data table.
# Last refresh: 2026-05-22.
#
# Reasoning-tier models (o1/o3/DeepSeek-R1) intentionally NOT included
# because the perf formula undercounts: their wall-clock includes hidden
# reasoning tokens not reported by the output_tokens metric. Tier-based
# calibration (anchored to arXiv:2505.09598's per-query measurements)
# handles reasoning models correctly.
# ---------------------------------------------------------------------------
MODEL_PERF = {
    # prefix (substring match): (TTFT_seconds, TPS_output_tokens_per_sec)
    "claude-haiku-4-5":      (0.80, 101),  # Artificial Analysis direct
    "claude-3-5-haiku":      (0.85,  90),  # estimated from family trend
    "claude-3-haiku":        (0.50, 130),  # historical (faster, older arch)
    "claude-3-7-sonnet":     (1.17,  80),  # AA: "Claude 4 Sonnet" TTFT, paper TPS
    "claude-sonnet-4-6":     (1.38,  61),  # AA: non-reasoning, low-effort
    "claude-sonnet-4":       (1.17,  78),  # AA direct
    "claude-3-5-sonnet":     (1.10,  85),  # estimated
    "claude-opus-4-7":       (2.50,  51),  # AA: max mode
    "claude-opus-4-6":       (2.40,  53),  # AA: max mode
    "claude-opus-4-5":       (2.20,  51),  # AA direct
    "claude-3-opus":         (2.30,  30),  # historical
    "gpt-4o-mini":           (0.50, 110),  # well-documented
    "gpt-4o":                (0.45,  80),
    "gpt-4.1-nano":          (0.30, 250),
}

# System power per tier (W) — combined GPU + non-GPU draw during inference.
# Calibrated against arXiv:2505.09598 per-query Wh figures so that
# energy_via_perf reproduces the paper's numbers for representative models.
TIER_SYSTEM_POWER_W = {
    "nano":         2000,   # small cluster (1-2 A100 effective)
    "small":        2500,   # ~2-3 A100 / 1 H100
    "medium":       2900,   # ~4 A100
    "large":        4900,   # 8 H100 TP=8 effective
    # reasoning tiers are intentionally absent — see MODEL_PERF comment.
}

# Two separate batching constants so the measurement and the production
# assumption can evolve independently:
#
# BATCH_SIZE_CALIBRATION
#     What arXiv:2505.09598 actually measured per-query Wh at. This is
#     baked into TIER_OUTPUT_WH numerically — we can't change it without
#     re-deriving the table from the paper.
#
# BATCH_SIZE_DEFAULT
#     Our best estimate of standard production batching. Provider
#     economics (mlechner.substack.com/p/the-economics-of-llm-inference-
#     batch) describe "dozens or hundreds of requests sharing the GPU,"
#     and provider tier structure (e.g. Anthropic's Opus 4.6 "fast tier"
#     at 2.5× speed / 3× price) confirms standard endpoints are batched
#     much more aggressively than research benchmarks. We pick 32 — low
#     end of "dozens," matching common vLLM/TGI max_num_seqs production
#     caps. Conservative enough to avoid under-counting; revise upward
#     if better signal lands.
#
# Per-query numbers (energy, both CO₂ components, water) are rescaled by
# BATCH_SIZE_CALIBRATION / effective_batch — see _batch_size_factor.
# Override the production assumption via LLMONBAR_BATCH_SIZE.
BATCH_SIZE_CALIBRATION = 8
BATCH_SIZE_DEFAULT = 32

MODEL_TIER = [
    # Anthropic
    ("claude-haiku-4",        "small"),
    ("claude-3-5-haiku",      "small"),
    ("claude-3-haiku",        "small"),
    ("claude-3-sonnet",       "medium"),
    ("claude-3-5-sonnet",     "large"),
    ("claude-3-7-sonnet",     "large"),
    ("claude-sonnet-4",       "large"),
    ("claude-3-opus",         "large"),
    ("claude-opus-4",         "large"),
    # OpenAI
    ("gpt-4.1-nano",          "nano"),
    ("gpt-4o-mini",           "small"),
    ("gpt-4.1-mini",          "small"),
    ("gpt-4o",                "medium"),
    ("gpt-4.1",               "medium"),
    ("o1-mini",               "reasoning"),
    ("o3-mini",               "reasoning"),
    ("o1",                    "reasoning"),
    ("o3",                    "reasoning"),
    # OS reasoning
    ("deepseek-r1",           "reasoning_xl"),
]


def tier_classification(model_id: str):
    """Return (tier, source) where source describes how we got there:
      'exact'    — matched a known prefix in MODEL_TIER
      'family'   — matched a family-name heuristic (haiku/sonnet/opus/etc.);
                   likely correct but not a curated entry
      'fallback' — no signal matched; defaulted to 'medium'. Treat numbers
                   for this model as unreliable.

    Used to surface unknown-model warnings in the stop summary.
    """
    m = (model_id or "").lower()
    for prefix, tier in MODEL_TIER:
        if prefix in m:
            return (tier, "exact")
    if "nano" in m:
        return ("nano", "family")
    if "haiku" in m or "mini" in m:
        return ("small", "family")
    if "opus" in m or "sonnet" in m or "4o" in m:
        return ("large", "family")
    if m.startswith("o") and any(c.isdigit() for c in m):
        return ("reasoning", "family")
    return ("medium", "fallback")


def tier_for(model_id: str) -> str:
    """Backwards-compatible tier lookup (drops the source label)."""
    return tier_classification(model_id)[0]


# ---------------------------------------------------------------------------
# Human-readable analogies.
#
# CARBON_MODES is a transport ladder, g CO₂ per km, ALL PER-VEHICLE
# (single-occupant for personal vehicles) so units stay consistent across
# the ladder. Used two ways:
#   1. As an emoji scale for the statusline: pick the largest mode whose
#      g/km ≤ session total, i.e. "your CO₂ ≈ N km in this mode."
#   2. As the unit for text analogies in the stop summary and /eco report.
#
# Sources (refresh annually with the rest of the data table):
#   - EU TREMOVE / ICCT: 50cc ICE moped ~70-80 g/km tailpipe.
#   - EU EEA: mid-size motorcycle (ICE) ~140-160 g/km tailpipe.
#   - EPA: average passenger vehicle 404 g CO₂/mi ≈ 251 g/km tailpipe
#     (single occupant). Rounded to 200 here as a fleet-mid representative.
#   - Heavy-duty diesel (US EPA SmartWay): semi-truck ~870 g/km.
#   - US EPA + IEA: diesel freight locomotive on a typical consist
#     ~2500-3500 g CO₂/km (whole train, not per-tonne).
#   - Bike / e-scooter are lifecycle (manufacturing amortized over km).
#
# Mass-transit modes (electric train, bus) are intentionally NOT included
# because their natural unit is g CO₂/passenger-km, which doesn't compose
# cleanly with the per-vehicle rungs without misleading the reader. A
# future "transit-equivalent" mode could surface those separately.
# ---------------------------------------------------------------------------
CARBON_MODES = [
    (    5, "🚲",  "bike"),
    (   17, "🛴",  "e-scooter"),
    (   75, "🛵",  "moped"),
    (  150, "🏍️", "motorcycle"),
    (  200, "🚙",  "gas car"),
    (  870, "🚛",  "semi-truck"),
    ( 3000, "🚂",  "diesel freight train"),
]

# Water scale → single emoji that signals magnitude.
WATER_SCALE_ML = [
    (    100, "💧"),   # < 100 mL: drop
    (   5000, "🥛"),   # < 5 L:    glass-class
    ( 100000, "🚿"),   # < 100 L:  shower-class
    (1000000, "🛁"),   # < 1000 L: bath-class
]
WATER_OVER_EMOJI = "🏊"


def carbon_emoji(g_co2: float) -> str:
    if g_co2 <= 0:
        return "✨"
    chosen = CARBON_MODES[0]
    for cand in CARBON_MODES:
        if cand[0] <= g_co2:
            chosen = cand
    return chosen[1]


def carbon_analogy(g_co2: float) -> str:
    if g_co2 <= 0:
        return "negligible"
    chosen = CARBON_MODES[0]
    for cand in CARBON_MODES:
        if cand[0] <= g_co2:
            chosen = cand
    g_per_km, _, name = chosen
    dist_km = g_co2 / g_per_km
    if dist_km < 1:
        return f"≈ {dist_km*1000:.0f} m by {name}"
    if dist_km < 10:
        return f"≈ {dist_km:.2f} km by {name}"
    return f"≈ {dist_km:.1f} km by {name}"


def water_emoji(ml: float) -> str:
    for thresh, em in WATER_SCALE_ML:
        if ml < thresh:
            return em
    return WATER_OVER_EMOJI


def water_analogy(ml: float) -> str:
    if ml < 5:    return "less than a sip"
    if ml < 25:   return "a few sips"
    if ml < 120:  return f"≈ {round(ml/10)} sips"
    if ml < 480:
        glasses = ml / 240
        if 0.95 <= glasses <= 1.05: return "≈ 1 glass"
        if glasses < 1:             return f"≈ {glasses:.1f} of a glass"
        return f"≈ {glasses:.1f} glasses"
    if ml < 5000:
        bottles = ml / 500
        if 0.95 <= bottles <= 1.05: return "≈ 1 water bottle"
        return f"≈ {bottles:.1f} water bottles"
    L = ml / 1000
    if L < 100:   return f"≈ {L/6:.1f} min of shower"
    if L < 1000:  return f"≈ {L/65:.0f} showers"
    return f"≈ {L/250:.2f} bathtubs"


def _env_bool(name: str, default: bool = True) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() not in ("0", "false", "no", "off", "")


def _batch_size() -> int:
    """Effective production batch size (env override or BATCH_SIZE_DEFAULT)."""
    raw = (os.environ.get("LLMONBAR_BATCH_SIZE") or "").strip()
    if not raw:
        return BATCH_SIZE_DEFAULT
    try:
        b = int(raw)
        return b if b > 0 else BATCH_SIZE_DEFAULT
    except ValueError:
        return BATCH_SIZE_DEFAULT


def _batch_size_factor() -> float:
    """Scaling applied to per-query energy.

    Paper measured at B=BATCH_SIZE_CALIBRATION. Per-query share of GPU
    resources is inversely proportional to batch size, so re-attributing
    to a different assumed batch B' rescales energy (and downstream CO₂
    & water) by BATCH_SIZE_CALIBRATION / B'. Larger B' ⇒ smaller per-query
    impact, which is the correct direction for batching efficiency.
    """
    return BATCH_SIZE_CALIBRATION / _batch_size()


# ---------------------------------------------------------------------------
# Supply-side: data-center efficiency per AWS region.
#
# Carbon and source-water intensity are NOT included here — those are
# computed from the per-region marginal fuel mix below (see
# AI_MARGINAL_FUEL_MIX), since the right number for a *new* AI query is
# the marginal mix being added to meet new load, not the regional grid
# average that includes legacy clean generation.
#
# PUE sources: AWS 2024 sustainability report (trailing regional averages).
# WUE_site sources: AWS 2024 sustainability report.
# Refresh annually.
# ---------------------------------------------------------------------------
REGION_DEFAULTS = {
    # region:        (PUE,  WUE_site L/kWh)
    "us-east-1":     (1.15, 0.18),  # N. Virginia
    "us-east-2":     (1.15, 0.18),  # Ohio
    "us-west-2":     (1.12, 0.10),  # Oregon
    "eu-west-1":     (1.14, 0.16),  # Ireland
    "eu-central-1":  (1.13, 0.16),  # Frankfurt
    "ap-northeast-1":(1.20, 0.20),  # Tokyo
}
DEFAULT_REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Marginal fuel mix for AI compute, by region — and the per-fuel CO₂/water
# intensities those mixes are evaluated against.
#
# The argument for marginal-not-average:
#   New AI load is met by *new* generation capacity. In most US regions
#   that's gas (combined-cycle plants on grid + simple-cycle turbines
#   like Memphis Colossus off-grid); in Europe and parts of Asia it's
#   mostly renewables. Using the regional grid average undercounts the
#   carbon of NEW load in gas-expanding regions, and overcounts it in
#   regions where the legacy grid still has coal but new builds are clean.
#
# Sources:
#   - IPCC AR6 WG3 Annex II median lifecycle values for FUEL_CIF.
#   - NREL water-consumption studies, arXiv:2505.09598 for FUEL_WUE_SOURCE.
#   - IEA "Energy and AI" 2024 report for regional marginal mix (US gas-
#     heavy at >40% new supply via gas; EU at 85% low-carbon by 2030;
#     Japan/Korea ~60% low-carbon by 2030; China still coal-dominant).
#   - EIA AEO 2024, Ember 2024 for region-specific calibration.
#
# Notes:
#   - "gas_sc" (simple-cycle turbines, ~600 gCO₂/kWh) captures both
#     grid-connected peaker plants AND the new Colossus-style off-grid
#     turbines (xAI Memphis; Anthropic's reported ~220K-GPU SpaceX deal).
#     No off-grid binary needed — it's just another fuel in the mix.
#   - Hydro lifecycle water is dominated by reservoir evaporation; the
#     17 L/kWh figure is one defensible mid-range; methodology varies.
#   - Refresh annually. As the energy transition advances, marginal mixes
#     shift cleaner in most regions (US East slower than US West / EU).
# ---------------------------------------------------------------------------
FUEL_CIF_G_PER_KWH = {     # lifecycle CO₂e, IPCC AR6 medians
    "coal":       820,
    "gas_cc":     400,     # combined-cycle natural gas
    "gas_sc":     600,     # simple-cycle turbine (peakers + Colossus-class)
    "oil":        650,
    "nuclear":     12,
    "solar":       40,     # solar PV lifecycle
    "wind":        15,
    "hydro":       24,     # reservoir lifecycle median
    "geothermal":  45,
    "biomass":    230,
}

FUEL_WUE_SOURCE_L_PER_KWH = {  # generation-side water consumption (lifecycle)
    "coal":       2.0,
    "gas_cc":     0.7,
    "gas_sc":     0.3,
    "oil":        1.5,
    "nuclear":    2.5,
    "solar":      0.01,
    "wind":       0.001,
    # Hydro is the most contested entry in this table. Published values
    # span ~0.04 to >200 L/kWh depending on allocation methodology (total
    # vs. marginal vs. economic vs. energy/flow). Mekonnen & Hoekstra 2012
    # ≈ 79 L/kWh (total allocation); NREL/Macknick 2012 ≈ 17 L/kWh
    # (what we use); Bakken et al. 2017 ≈ 1-5 L/kWh (marginal allocation).
    # All three are peer-reviewed; they're answering different questions
    # about how to attribute a shared resource. The 17 figure is the
    # most-cited mid-range value. It could be off by ~3× in either
    # direction. Pumped storage and run-of-river hydro are lumped in
    # here but actually consume much less. See README "The contested
    # hydro water number" for the full discussion.
    "hydro":     17.0,
    "geothermal": 5.0,
    "biomass":    2.5,
}

AI_MARGINAL_FUEL_MIX = {
    # Virginia / PJM: gas-heavy with growing solar, some nuclear baseload.
    "us-east-1": {
        "gas_cc": 0.40, "gas_sc": 0.25, "coal": 0.05,
        "nuclear": 0.08, "solar": 0.12, "wind": 0.08, "hydro": 0.02,
    },
    # Ohio / PJM West: gas + persistent legacy coal, modest renewables.
    "us-east-2": {
        "gas_cc": 0.45, "gas_sc": 0.15, "coal": 0.15,
        "nuclear": 0.05, "solar": 0.10, "wind": 0.08, "hydro": 0.02,
    },
    # Oregon / Pacific Northwest: hydro + wind dominant; very little fossil.
    "us-west-2": {
        "gas_cc": 0.15, "gas_sc": 0.05,
        "solar": 0.15, "wind": 0.30, "hydro": 0.35,
    },
    # Ireland: wind-dominant, gas backup, no coal.
    "eu-west-1": {
        "gas_cc": 0.20, "gas_sc": 0.05,
        "solar": 0.15, "wind": 0.55, "hydro": 0.05,
    },
    # Germany: solar+wind growing, gas backup, coal phaseout in progress.
    "eu-central-1": {
        "gas_cc": 0.25, "gas_sc": 0.05, "coal": 0.08,
        "solar": 0.32, "wind": 0.25, "hydro": 0.05,
    },
    # Tokyo: balanced; nuclear restarts contribute, gas large share.
    "ap-northeast-1": {
        "gas_cc": 0.35, "gas_sc": 0.10, "coal": 0.10,
        "nuclear": 0.20, "solar": 0.18, "wind": 0.04, "hydro": 0.03,
    },
}


def marginal_cif(region: str) -> float:
    """Effective kgCO₂/kWh for new AI compute in region, weighted by
    marginal fuel mix."""
    mix = AI_MARGINAL_FUEL_MIX.get(region) or AI_MARGINAL_FUEL_MIX[DEFAULT_REGION]
    g_per_kwh = sum(share * FUEL_CIF_G_PER_KWH[fuel] for fuel, share in mix.items())
    return g_per_kwh / 1000.0


def marginal_wue_source(region: str) -> float:
    """Effective L/kWh of generation-side water for new AI load in region."""
    mix = AI_MARGINAL_FUEL_MIX.get(region) or AI_MARGINAL_FUEL_MIX[DEFAULT_REGION]
    return sum(share * FUEL_WUE_SOURCE_L_PER_KWH[fuel] for fuel, share in mix.items())


def dominant_marginal_fuel(region: str) -> str:
    """Name of the largest-share fuel in the region's marginal mix (for
    display). Returns a short human label."""
    mix = AI_MARGINAL_FUEL_MIX.get(region) or AI_MARGINAL_FUEL_MIX[DEFAULT_REGION]
    return max(mix, key=mix.get)


# ---------------------------------------------------------------------------
# Scope 3 (embodied) carbon from GPU manufacturing, amortized.
#
# Inference operational carbon is one slice; the GPU itself has a
# manufacturing footprint that should be amortized over its lifetime use.
# vidur-energy (ozcanmiraay/vidur-energy, energy-tracking branch) publishes
# per-GPU manufacturing emissions:
#   A100 = 150 kg CO₂e, H100 = 180 kg, A40 = 100 kg.
# (Their calculator.py treats this as gpu_hours * mfg, which is
# dimensionally broken; we borrow the data, not the formula.)
#
# Assumed inference-GPU lifecycle:
#   4 years × 8760 h × ~70% duty cycle ≈ 24,500 effective use-hours.
# Datacenter GPUs run at much higher utilization than consumer cards.
#
# Both embodied and operational scale with GPU-time, so we express
# embodied as a single coefficient g CO₂e per Wh of operational energy:
#   H100: 180,000 g / 24,500 h = 7.35 g/h;
#         at typical decode draw ~0.6 × 700 W = 420 W ⇒ 0.0175 g/Wh.
#   A100: 150,000 g / 24,500 h = 6.12 g/h;
#         at ~0.6 × 400 W = 240 W ⇒ 0.0255 g/Wh.
# H100/H200 dominate the largest-impact models, so we lean H100. Refresh
# annually as new GPU LCA studies (or vidur-energy updates) land.
#
# Per-model precision: smaller models likely run on smaller GPUs. We map
# tier → GPU and look up the GPU-specific embodied coefficient. Variation
# across our GPU set is modest (~15%) — total carbon shifts by <1% from
# this refinement — but it's the right shape methodologically.
# ---------------------------------------------------------------------------
GPU_EMBODIED_G_PER_WH = {
    "A100": 0.0153,  # 150,000 g / 24,500 h / (0.6 × 400 W)
    "H100": 0.0175,  # 180,000 g / 24,500 h / (0.6 × 700 W)
    "A40":  0.0136,  # 100,000 g / 24,500 h / (0.6 × 300 W)
}

# Tier → likely deployed GPU. A100 for small/medium-class models, H100
# for large/reasoning. Refine as Anthropic/OpenAI deployment details
# become public.
TIER_GPU = {
    "nano":         "A100",
    "small":        "A100",
    "medium":       "A100",
    "large":        "H100",
    "reasoning":    "H100",
    "reasoning_xl": "H100",
}

# Default coefficient used when caller doesn't pass a tier (backwards
# compat). Picks the H100 value as before.
EMBODIED_CO2_G_PER_WH = GPU_EMBODIED_G_PER_WH["H100"]


def embodied_coefficient_for(tier: str) -> float:
    """g CO₂e per Wh for the GPU likely serving this tier."""
    gpu = TIER_GPU.get(tier, "H100")
    return GPU_EMBODIED_G_PER_WH.get(gpu, EMBODIED_CO2_G_PER_WH)


# ---------------------------------------------------------------------------
# Monte Carlo uncertainty bounds.
#
# Every input parameter is uncertain. Rather than hand-waving "±30%" on the
# final number, we draw N independent samples per call, each draw applying
# a multiplier sampled log-uniformly from the parameter's plausibility
# range, and report p10/p50/p90 percentiles. This matches what Carbonlog
# does (10K draws per model, explicit uncertainty bounds) but using our
# own data sources.
#
# Each profile is a (low_mult, high_mult) tuple — the multiplier applied
# to the point-estimate value. The ranges reflect genuine uncertainty in
# the literature, not made-up wiggle room:
#
#   energy_per_token: arXiv:2505.09598 reports ±30% on its measurements;
#                     production batching could shift another ±2× beyond
#                     that. Combined: 0.5–2.0×.
#   cif:              EM grid-CIF varies hour-to-hour by ~±20%; marginal
#                     vs avg framing adds another ±10%. Net: ±30%.
#   embodied:         GPU LCA studies span ~50–200 kg per H100 with
#                     methodological choices (cradle-to-gate vs full).
#                     Plus duty-cycle uncertainty. 0.5–2.0× is generous
#                     but not unreasonable.
#   wue_source:       Dominated by hydro allocation methodology — see
#                     "The contested hydro water number" in README.
#                     Region-specific but kept tight here because per-fuel
#                     ranges are baked into the marginal weighting.
#   pue:              AWS publishes stable trailing averages; small range.
#
# Sampling is log-uniform within each range so wide ranges don't get
# dominated by the upper end. Independent draws per parameter capture
# methodological uncertainty in the pipeline as a whole.
# ---------------------------------------------------------------------------
UNCERTAINTY_PROFILES = {
    "energy_per_token": (0.5,  2.0),
    "cif":              (0.7,  1.3),
    "embodied":         (0.5,  2.0),
    "wue_source":       (0.6,  1.7),
    "pue":              (0.97, 1.05),
}
MC_DRAWS = 10000  # matches Carbonlog's published draw count
MC_RNG = random.Random()  # module-level RNG so tests can seed it

# Scale-invariant ratios:
# Our MC samples MULTIPLIERS that are then applied to point estimates.
# The relative shape of the resulting distribution (p10/median, p90/median)
# doesn't depend on the size of the point estimate — it's determined by the
# methodology constants only. So we compute ratios per region ONCE, cache
# them, and apply them to any cumulative state by multiplication. Per-turn
# Stop hook cost becomes ~0; the user sees current bounds every turn.
#
# Cache file path defined below near CACHE_DIR. Helpers _load_ratios /
# _compute_region_ratios / _bounds_from_ratios live after CACHE_DIR.


def _sample(profile_key: str) -> float:
    """Log-uniform draw from the uncertainty profile."""
    low, high = UNCERTAINTY_PROFILES[profile_key]
    return math.exp(MC_RNG.uniform(math.log(low), math.log(high)))


def _percentiles(values, points=(0.10, 0.50, 0.90)):
    """Return values at the given percentiles. Uses linear interpolation."""
    sv = sorted(values)
    n = len(sv)
    out = []
    for p in points:
        if n == 0:
            out.append(0.0)
            continue
        idx = p * (n - 1)
        lo = int(idx)
        hi = min(lo + 1, n - 1)
        frac = idx - lo
        out.append(sv[lo] * (1 - frac) + sv[hi] * frac)
    return tuple(out)

CACHE_DIR = Path.home() / ".cache" / "llmonbar"
REGION_CACHE = CACHE_DIR / "region.json"
HISTORY_LOG = CACHE_DIR / "history.jsonl"
PREFS_FILE = CACHE_DIR / "prefs.json"
MC_RATIOS_CACHE = CACHE_DIR / "mc-ratios.json"
REGION_CACHE_TTL_SEC = 7 * 24 * 3600
LIVE_CIF_TTL_SEC = 3600  # 1 hour — live grid CIF varies on this timescale
HISTORY_K_PER_SESSION = 5  # last-N records per session_id kept by compact()


def _mc_inputs_fingerprint(region: str) -> str:
    """Hash everything that affects this region's MC ratios. Cache lookups
    compare fingerprints so any methodology change auto-invalidates."""
    import hashlib
    relevant = {
        "profiles": dict(UNCERTAINTY_PROFILES),
        "embodied": EMBODIED_CO2_G_PER_WH,
        "n_draws":  MC_DRAWS,
        "region":   region,
        "pue_wue":  REGION_DEFAULTS.get(region),
        "cif":      marginal_cif(region),
        "wue_src":  marginal_wue_source(region),
    }
    blob = json.dumps(relevant, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def _compute_region_ratios(region: str) -> dict:
    """Run MC once with energy=1 to derive p10/p50 and p90/p50 ratios per
    metric. These ratios are scale-invariant — they describe the shape of
    the uncertainty distribution, independent of the size of the input."""
    cif = marginal_cif(region)
    mc = mc_session(1.0, region, cif)
    out = {}
    for metric in ("co2_g", "co2_g_operational", "co2_g_embodied", "water_ml"):
        p50 = mc[metric]["p50"]
        if p50 > 0:
            out[metric] = {
                "lo": mc[metric]["p10"] / p50,
                "hi": mc[metric]["p90"] / p50,
            }
        else:
            # Defensive fallback — never reached in the normal flow because
            # mc_session(energy=1.0, ...) always produces p50 > 0. Set to
            # the *widest* defensible spread (~product of energy ×0.5–2.0
            # and cif ×0.7–1.3) so any future caller that hits this path
            # degrades to a sensible uncertainty rather than silently
            # claiming zero.
            out[metric] = {"lo": 0.4, "hi": 2.0}
    return out


def get_region_ratios(region: str) -> dict:
    """Return cached scale-invariant ratios for region, recomputing if the
    cache is missing or methodology fingerprint has changed."""
    fp = _mc_inputs_fingerprint(region)
    cache = {}
    if MC_RATIOS_CACHE.exists():
        try:
            cache = json.loads(MC_RATIOS_CACHE.read_text())
        except (json.JSONDecodeError, OSError):
            cache = {}
    by_region = cache.setdefault("by_region", {})
    entry = by_region.get(region)
    if entry and entry.get("fingerprint") == fp:
        return entry["ratios"]
    # Recompute and persist
    ratios = _compute_region_ratios(region)
    by_region[region] = {"fingerprint": fp, "ratios": ratios}
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        MC_RATIOS_CACHE.write_text(json.dumps(cache))
    except OSError:
        pass
    return ratios


def bounds_from_ratios(summary: dict, region: str) -> dict:
    """Apply cached scale-invariant ratios to a summary's point estimates,
    returning per-metric p10/p50/p90 dicts (same shape as mc_session)."""
    ratios = get_region_ratios(region)
    out = {}
    for metric in ("co2_g", "co2_g_operational", "co2_g_embodied", "water_ml"):
        v = summary.get(metric, 0.0)
        out[metric] = {
            "p10": v * ratios[metric]["lo"],
            "p50": v,
            "p90": v * ratios[metric]["hi"],
        }
    out["n_draws"] = MC_DRAWS  # for display consistency
    return out


def _compact_history(k: int = HISTORY_K_PER_SESSION):
    """Rewrite HISTORY_LOG keeping only the last `k` records per session_id.
    Returns (before_count, after_count). Atomic via .tmp + rename."""
    if not HISTORY_LOG.exists():
        return (0, 0)
    records = []
    with HISTORY_LOG.open() as f:
        for line in f:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    per_session = {}
    no_sid = []
    for r in records:
        sid = r.get("session_id")
        if sid:
            per_session.setdefault(sid, []).append(r)
        else:
            no_sid.append(r)
    out = list(no_sid)
    for sid, recs in per_session.items():
        out.extend(recs[-k:])
    tmp = HISTORY_LOG.with_suffix(".tmp")
    with tmp.open("w") as f:
        for r in out:
            f.write(json.dumps(r) + "\n")
    tmp.replace(HISTORY_LOG)
    return (len(records), len(out))


def _load_prefs() -> dict:
    """User-toggleable preferences (set via /eco on/off). Defaults statusline on."""
    defaults = {"statusline_enabled": True}
    if not PREFS_FILE.exists():
        return defaults
    try:
        return {**defaults, **json.loads(PREFS_FILE.read_text())}
    except (json.JSONDecodeError, OSError):
        return defaults


def _save_prefs(prefs: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    PREFS_FILE.write_text(json.dumps(prefs, indent=2))


def _statusline_enabled() -> bool:
    return bool(_load_prefs().get("statusline_enabled", True))

# We can't actually observe Anthropic's serving region (api.anthropic.com is
# on Anthropic-owned IPs, not AWS edge). Instead we geolocate the *local*
# machine's public IP and assume traffic is routed to a nearby region. This
# is a proxy, not a measurement — but it's closer to truth than hardcoding
# us-east-1 for everyone, especially for non-US users.
GEOLOCATE_URL = "https://ipapi.co/json/"

# Country (or "US-<state>") → most-likely AWS serving region in REGION_DEFAULTS.
# Keep narrow: only map to regions we have CIF/WUE numbers for.
GEO_TO_REGION = {
    # United States, broken out by state where it changes the answer
    "US-WA": "us-west-2", "US-OR": "us-west-2", "US-CA": "us-west-2",
    "US-NV": "us-west-2", "US-AZ": "us-west-2", "US-ID": "us-west-2",
    "US-UT": "us-west-2", "US-MT": "us-west-2", "US-WY": "us-west-2",
    "US-CO": "us-west-2", "US-NM": "us-west-2", "US-AK": "us-west-2",
    "US-HI": "us-west-2",
    "US-OH": "us-east-2", "US-MI": "us-east-2", "US-IN": "us-east-2",
    "US-KY": "us-east-2", "US-WV": "us-east-2", "US-IL": "us-east-2",
    "US-WI": "us-east-2", "US-MO": "us-east-2", "US-IA": "us-east-2",
    "US-MN": "us-east-2", "US-KS": "us-east-2", "US-NE": "us-east-2",
    "US-ND": "us-east-2", "US-SD": "us-east-2", "US-OK": "us-east-2",
    "US-AR": "us-east-2", "US-TN": "us-east-2",
    # everything else US (east coast / south) → us-east-1
    "US": "us-east-1", "CA": "us-east-1", "MX": "us-east-1",
    # Europe
    "IE": "eu-west-1", "GB": "eu-west-1", "PT": "eu-west-1",
    "ES": "eu-west-1", "FR": "eu-west-1", "IT": "eu-west-1",
    "DE": "eu-central-1", "AT": "eu-central-1", "CH": "eu-central-1",
    "NL": "eu-central-1", "BE": "eu-central-1", "DK": "eu-central-1",
    "SE": "eu-central-1", "NO": "eu-central-1", "FI": "eu-central-1",
    "PL": "eu-central-1", "CZ": "eu-central-1",
    # Asia-Pacific
    "JP": "ap-northeast-1", "KR": "ap-northeast-1", "TW": "ap-northeast-1",
    "HK": "ap-northeast-1", "SG": "ap-northeast-1", "AU": "ap-northeast-1",
    "NZ": "ap-northeast-1",
}


def detect_region(force_refresh: bool = False, verbose: bool = False):
    """Geolocate local public IP → guess nearest serving region. Cached one week."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if not force_refresh and REGION_CACHE.exists():
        try:
            data = json.loads(REGION_CACHE.read_text())
            if time.time() - data.get("ts", 0) < REGION_CACHE_TTL_SEC:
                if verbose:
                    return data
                return data.get("region", DEFAULT_REGION)
        except (json.JSONDecodeError, OSError):
            pass

    region = DEFAULT_REGION
    source = "fallback"
    detail = {}
    try:
        req = urllib.request.Request(GEOLOCATE_URL,
                                     headers={"User-Agent": "llmonbar/0.1"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            geo = json.load(resp)
        country = geo.get("country") or geo.get("country_code") or ""
        # ipapi.co region field is the subdivision name; region_code is the
        # 2-letter state code we want
        state = geo.get("region_code") or ""
        key_state = f"{country}-{state}" if country == "US" and state else None
        guess = (GEO_TO_REGION.get(key_state) if key_state else None) \
                or GEO_TO_REGION.get(country)
        if guess and guess in REGION_DEFAULTS:
            region = guess
            source = "geolocated"
        detail = {"country": country, "state": state, "city": geo.get("city", "")}
    except Exception as exc:
        detail = {"error": str(exc)}

    record = {"region": region, "source": source, "detail": detail, "ts": time.time()}
    try:
        REGION_CACHE.write_text(json.dumps(record))
    except OSError:
        pass
    return record if verbose else region


# ---------------------------------------------------------------------------
# Live grid carbon intensity.
#
# Two providers, selected via LLMONBAR_LIVE_CIF env (default 'auto'):
#   - 'electricitymaps' — uses ELECTRICITYMAPS_API_KEY. Broadest coverage.
#                         Returns gCO2eq/kWh for the requested zone.
#   - 'watttime'        — uses WATTTIME_USERNAME / WATTTIME_PASSWORD.
#                         US-only. Free tier returns only a relative signal
#                         index (0-100), not absolute kg/kWh; stubbed for v0.3.
# 'auto' picks the first that has credentials; 'off' forces static fallback.
# Result is cached at ~/.cache/llmonbar/cif-<region>.json for 1 hour.
# ---------------------------------------------------------------------------
EM_ZONE = {
    "us-east-1":      "US-MIDA-PJM",   # PJM Mid-Atlantic (Virginia)
    "us-east-2":      "US-MIDA-PJM",   # AWS Columbus also PJM
    "us-west-2":      "US-NW-BPAT",    # Bonneville (Oregon)
    "eu-west-1":      "IE",
    "eu-central-1":   "DE",
    "ap-northeast-1": "JP-TK",
}


def _cif_cache_path(region: str) -> Path:
    return CACHE_DIR / f"cif-{region}.json"


def _read_cif_cache(region: str):
    p = _cif_cache_path(region)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text())
        if time.time() - data.get("ts", 0) < LIVE_CIF_TTL_SEC:
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return None


def _write_cif_cache(region: str, cif: float, source: str):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        _cif_cache_path(region).write_text(json.dumps({
            "cif_kgco2_per_kwh": cif, "source": source, "ts": time.time(),
        }))
    except OSError:
        pass


def _fetch_em_cif(region: str):
    key = os.environ.get("ELECTRICITYMAPS_API_KEY")
    zone = EM_ZONE.get(region)
    if not key or not zone:
        return None
    url = f"https://api.electricitymap.org/v3/carbon-intensity/latest?zone={zone}"
    req = urllib.request.Request(url, headers={
        "auth-token": key,
        "User-Agent": "llmonbar/0.2",
    })
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.load(resp)
        ci_g_per_kwh = float(data.get("carbonIntensity"))
        return ci_g_per_kwh / 1000.0
    except Exception:
        return None


def _fetch_wt_cif(region: str):
    # TODO(v0.3): wire up WattTime.
    # 1. POST https://api.watttime.org/login with HTTP Basic auth
    #    (WATTTIME_USERNAME, WATTTIME_PASSWORD) to get a JWT.
    # 2. Map AWS region → WattTime balancing authority (US only):
    #      us-east-1 → "DOM"  (Dominion / PJM-Virginia)
    #      us-east-2 → "PJM_AEP"
    #      us-west-2 → "BPAT"
    # 3. GET /v3/historical for recent MOER (marginal operating emissions),
    #    average, convert lbsCO2/MWh → kgCO2/kWh (× 0.0004536).
    # Absolute MOER requires the paid AER tier; free tier returns only the
    # relative signal index (0-100), which isn't directly comparable.
    return None


def get_cif(region: str):
    """Return (cif_kgco2_per_kwh, source_label).

    source_label ∈ {'marginal', 'electricitymaps', 'watttime', 'cached:<name>'}.
    Static fallback is the per-region marginal mix CIF, which reflects the
    fuels powering NEW AI compute. Live CIF (ElectricityMaps / WattTime)
    overrides when credentials are set — note those report current grid
    intensity, which is closer to average than marginal.
    """
    static = marginal_cif(region)
    mode = os.environ.get("LLMONBAR_LIVE_CIF", "auto").strip().lower()
    if mode == "off":
        return (static, "marginal")

    cached = _read_cif_cache(region)
    if cached:
        return (float(cached["cif_kgco2_per_kwh"]),
                f"cached:{cached.get('source', 'unknown')}")

    candidates = []
    if mode in ("auto", "electricitymaps"):
        candidates.append(("electricitymaps", _fetch_em_cif))
    if mode in ("auto", "watttime"):
        candidates.append(("watttime", _fetch_wt_cif))

    for name, fn in candidates:
        try:
            v = fn(region)
        except Exception:
            v = None
        if v is not None and v > 0:
            _write_cif_cache(region, v, name)
            return (v, name)

    return (static, "marginal")


# ---------------------------------------------------------------------------
# Math
# ---------------------------------------------------------------------------
def _lookup_model_perf(model_id: str):
    """Return (TTFT, TPS) for the longest-matching MODEL_PERF prefix, or None."""
    m = (model_id or "").lower()
    for prefix in sorted(MODEL_PERF.keys(), key=len, reverse=True):
        if prefix in m:
            return MODEL_PERF[prefix]
    return None


def _energy_via_perf(model: str, in_tok: int, out_tok: int) -> float:
    """Carbonlog-style energy calc using per-model TTFT/TPS + tier power.

    Returns None when we can't apply this path (no perf data, or model is
    in a reasoning tier where output_tokens undercounts work done).
    Input tokens contribute via TTFT (which AA measures with prefill);
    cache_read tokens are skipped (negligible vs decode).
    """
    perf = _lookup_model_perf(model)
    if perf is None:
        return None
    tier = tier_for(model)
    if tier not in TIER_SYSTEM_POWER_W:
        return None  # reasoning tiers fall back
    ttft, tps = perf
    sys_power_w = TIER_SYSTEM_POWER_W[tier]
    batch = _batch_size()
    inference_seconds = ttft + (out_tok / tps)
    return (inference_seconds * sys_power_w / 3600.0) / batch


def energy_wh(model: str, in_tok: int, out_tok: int, cache_read_tok: int = 0) -> float:
    # Priority 1: per-model TTFT/TPS via Artificial Analysis when available.
    via_perf = _energy_via_perf(model, in_tok, out_tok)
    if via_perf is not None:
        return via_perf
    # Priority 2: tier-based with paper calibration.
    e_out = TIER_OUTPUT_WH[tier_for(model)]
    raw = (
        out_tok * e_out
        + in_tok * e_out * INPUT_WH_FRACTION
        + cache_read_tok * e_out * INPUT_WH_FRACTION * CACHE_READ_WH_FRACTION
    )
    return raw * _batch_size_factor()


def impact(energy_wh_val: float, region: str = DEFAULT_REGION,
           cif_kgco2: float = None, tier: str = None):
    """Point-estimate impact. No Monte Carlo here — MC is applied once per
    invocation (Stop hook, /eco report) on the aggregate, not per call.

    When `tier` is provided, embodied carbon uses the GPU likely serving
    that tier (A100 for small/medium, H100 for large/reasoning) instead
    of the default H100 coefficient.
    """
    pue, wue_site = REGION_DEFAULTS.get(region, REGION_DEFAULTS[DEFAULT_REGION])
    cif = cif_kgco2 if cif_kgco2 is not None else marginal_cif(region)
    wue_source = marginal_wue_source(region)
    embodied_k = embodied_coefficient_for(tier) if tier else EMBODIED_CO2_G_PER_WH
    e_kwh = energy_wh_val / 1000.0
    co2_g_operational = e_kwh * cif * 1000.0
    co2_g_embodied = energy_wh_val * embodied_k
    water_ml = ((e_kwh / pue) * wue_site + e_kwh * wue_source) * 1000.0
    return {
        "energy_wh": energy_wh_val,
        "co2_g": co2_g_operational + co2_g_embodied,
        "co2_g_operational": co2_g_operational,
        "co2_g_embodied": co2_g_embodied,
        "water_ml": water_ml,
        "region": region,
        "pue": pue,
        "cif_kgco2_per_kwh": cif,
        "embodied_g_per_wh": embodied_k,
        "dominant_fuel": dominant_marginal_fuel(region),
    }


def _stats(values):
    p = _percentiles(values)
    return {"p10": p[0], "p50": p[1], "p90": p[2]}


def mc_session(energy_wh_total, region, cif, n=None):
    """Per-invocation Monte Carlo on an aggregate session/grand total.

    Samples each uncertain parameter ONCE per draw and applies that draw
    uniformly to the aggregate energy. Correct semantics: if methodology
    is wrong in direction X, every call in this session is wrong in
    direction X by the same factor. Sampling per call would falsely
    treat correlated errors as independent.

    Returns p10/p50/p90 ranges for the four headline metrics.
    """
    n = n if n is not None else MC_DRAWS
    pue_point, wue_site = REGION_DEFAULTS.get(region, REGION_DEFAULTS[DEFAULT_REGION])
    wue_source_point = marginal_wue_source(region)
    co2s, co2s_op, co2s_em, waters = [], [], [], []
    for _ in range(n):
        e = energy_wh_total * _sample("energy_per_token")
        cif_d = cif * _sample("cif")
        emb_k = EMBODIED_CO2_G_PER_WH * _sample("embodied")
        wue_s = wue_source_point * _sample("wue_source")
        pue = pue_point * _sample("pue")
        e_kwh = e / 1000.0
        op = e_kwh * cif_d * 1000.0
        em = e * emb_k
        w = ((e_kwh / pue) * wue_site + e_kwh * wue_s) * 1000.0
        co2s_op.append(op)
        co2s_em.append(em)
        co2s.append(op + em)
        waters.append(w)
    return {
        "co2_g":             _stats(co2s),
        "co2_g_operational": _stats(co2s_op),
        "co2_g_embodied":    _stats(co2s_em),
        "water_ml":          _stats(waters),
        "n_draws": n,
    }


# ---------------------------------------------------------------------------
# Transcript parsing is delegated to a parser module (see parsers/).
# Currently `parsers.claude_code.parse_transcript` is the only one shipped;
# adding Cursor / Continue.dev / SDK log parsers is purely additive — see
# parsers/__init__.py for the interface.
# ---------------------------------------------------------------------------


def session_impact(transcript_path: str, region: str,
                   cif_kgco2: float = None, cif_source: str = "static"):
    """Aggregate impact across a session's assistant turns.

    Aggregates per-model rather than recomputing on the energy total —
    necessary because per-tier embodied coefficients differ (Haiku on A100
    vs Sonnet on H100), so the session embodied total can't be derived
    from session energy alone.
    """
    t = parse_transcript(transcript_path)
    total_e = 0.0
    total_op = 0.0
    total_em = 0.0
    total_water = 0.0
    by_model = {}
    for model, (i, o, cr) in t["model_tokens"].items():
        tier, tier_source = tier_classification(model)
        e = energy_wh(model, i, o, cr)
        m_impact = impact(e, region, cif_kgco2, tier=tier)
        m_impact["tokens"] = {"in": i, "out": o, "cache_read": cr}
        m_impact["tier"] = tier
        m_impact["tier_source"] = tier_source
        by_model[model] = m_impact
        total_e += e
        total_op += m_impact["co2_g_operational"]
        total_em += m_impact["co2_g_embodied"]
        total_water += m_impact["water_ml"]
    pue, _wue_site = REGION_DEFAULTS.get(region, REGION_DEFAULTS[DEFAULT_REGION])
    summary = {
        "energy_wh": total_e,
        "co2_g": total_op + total_em,
        "co2_g_operational": total_op,
        "co2_g_embodied": total_em,
        "water_ml": total_water,
        "region": region,
        "pue": pue,
        "cif_kgco2_per_kwh": cif_kgco2 if cif_kgco2 is not None else marginal_cif(region),
        "dominant_fuel": dominant_marginal_fuel(region),
        "turns": t["turns"],
        "cif_source": cif_source,
        "tokens": {
            "in": t["in"], "out": t["out"],
            "cache_read": t["cache_read"], "cache_create": t["cache_create"],
        },
    }
    return summary, by_model


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------
def fmt_g(x: float) -> str:
    if x < 1:    return f"{x*1000:.0f}mg"
    if x < 1000: return f"{x:.2f}g"
    return f"{x/1000:.2f}kg"


def fmt_ml(x: float) -> str:
    if x < 0.5:  return "<1mL"
    if x < 10:   return f"{x:.1f}mL"
    if x < 1000: return f"{x:.0f}mL"
    return f"{x/1000:.2f}L"


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------
def _read_stdin_json():
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}


def _share_str(summary: dict, which: str) -> str:
    """Inline ` (NN%)` annotation for the given token category, or empty
    string if the summary has no token totals."""
    t = summary.get("tokens") or {}
    shares = token_energy_shares(t.get("in", 0), t.get("out", 0), t.get("cache_read", 0))
    if not shares:
        return ""
    pct = shares.get(which, 0) * 100
    return f" ({pct:.0f}%)"


def cmd_statusline():
    # Read stdin so we don't deadlock the Claude Code statusline pipe even
    # when output is suppressed via /eco off.
    data = _read_stdin_json()
    if not _statusline_enabled():
        return
    transcript = data.get("transcript_path", "")
    region = detect_region()
    cif, source = get_cif(region)
    summary, _ = session_impact(transcript, region, cif, source)

    show_emoji = _env_bool("LLMONBAR_EMOJI", True)
    co2 = summary["co2_g"]
    h2o = summary["water_ml"]
    co2_em = f" {carbon_emoji(co2)}" if show_emoji else ""
    h2o_em = f" {water_emoji(h2o)}" if show_emoji else ""
    print(f"🌍 {fmt_g(co2)}{co2_em} · {fmt_ml(h2o)}{h2o_em} · {summary['turns']} turns")


def cmd_stop(quiet: bool = False):
    data = _read_stdin_json()
    transcript = data.get("transcript_path", "")
    session_id = data.get("session_id", "unknown")
    cwd = data.get("cwd") or os.getcwd()
    region = detect_region()
    cif, source = get_cif(region)
    summary, by_model = session_impact(transcript, region, cif, source)

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "cwd": cwd,
        "region": region,
        "summary": summary,
        "by_model": by_model,
    }
    try:
        with HISTORY_LOG.open("a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass

    if quiet or summary["turns"] == 0:
        return

    show_analogies = _env_bool("LLMONBAR_ANALOGIES", True)
    co2 = summary["co2_g"]
    h2o = summary["water_ml"]
    co2_op = summary.get("co2_g_operational", co2)
    co2_em = summary.get("co2_g_embodied", 0.0)

    # Scale-invariant ratios: cached per region, ~zero per-turn cost.
    # Bounds reflect *current* cumulative state, not turn 1's. Cache
    # auto-regenerates if the methodology (UNCERTAINTY_PROFILES,
    # EMBODIED_CO2_G_PER_WH, region's fuel mix) changes.
    bounds = bounds_from_ratios(summary, region) if summary["energy_wh"] > 0 else None
    summary["mc"] = bounds

    def _range(metric_key, fmt):
        if not bounds:
            return ""
        b = bounds[metric_key]
        return f"  range {fmt(b['p10'])}–{fmt(b['p90'])}"

    co2_line = f"  CO₂:    {fmt_g(co2):<8}  {carbon_emoji(co2)}"
    h2o_line = f"  H₂O:    {fmt_ml(h2o):<8}  {water_emoji(h2o)}"
    if show_analogies:
        co2_line += f"  ({carbon_analogy(co2)})"
        h2o_line += f"  ({water_analogy(h2o)})"
    co2_line += _range("co2_g", fmt_g)
    h2o_line += _range("water_ml", fmt_ml)

    split_line = ""
    if co2 > 0 and co2_em > 0:
        em_pct = co2_em / co2 * 100
        split_line = (
            f"\n          operational: {fmt_g(co2_op)} · "
            f"embodied: {fmt_g(co2_em)} ({em_pct:.0f}%)"
        )
    dominant = summary.get("dominant_fuel", "?")
    cif_g = summary.get("cif_kgco2_per_kwh", 0) * 1000
    print(
        f"\n— session impact (region={region}, CIF={cif_g:.0f} g/kWh via "
        f"{source}, mostly {dominant}, batch={_batch_size()}) —\n"
        f"  turns:  {summary['turns']}\n"
        f"  tokens: in={summary['tokens']['in']:,}{_share_str(summary, 'in')}  "
        f"out={summary['tokens']['out']:,}{_share_str(summary, 'out')}  "
        f"cache_read={summary['tokens']['cache_read']:,}{_share_str(summary, 'cache')}\n"
        f"  energy: {summary['energy_wh']:.3f} Wh\n"
        f"{co2_line}{split_line}\n"
        f"{h2o_line}"
    )

    # Surface any models that were classified by heuristic rather than by an
    # exact MODEL_TIER entry, so users can see when numbers depend on a guess.
    family_hits = [(m, info["tier"]) for m, info in by_model.items()
                   if info.get("tier_source") == "family"]
    fallback_hits = [(m, info["tier"]) for m, info in by_model.items()
                     if info.get("tier_source") == "fallback"]
    if family_hits or fallback_hits:
        print("\n  model classification notes:")
        for model, tier in family_hits:
            print(f"    · {model} → '{tier}' tier "
                  f"(matched by family-name heuristic; likely correct)")
        for model, tier in fallback_hits:
            print(f"    ⚠ {model} → defaulted to '{tier}' tier — "
                  f"no signal matched, numbers may be off significantly")
        print(f"  add to MODEL_TIER in llmonbar.py for a curated classification.")


def cmd_eco(args):
    """Dispatcher invoked by the /eco slash command. Defaults to report."""
    sub = (args[0] if args else "report").lower()
    if sub in ("", "report"):
        cmd_report()
    elif sub == "on":
        prefs = _load_prefs()
        prefs["statusline_enabled"] = True
        _save_prefs(prefs)
        print("eco statusline: on  (visible from next turn onward)")
    elif sub == "off":
        prefs = _load_prefs()
        prefs["statusline_enabled"] = False
        _save_prefs(prefs)
        print("eco statusline: off  (Stop hook still records to history)")
    elif sub == "status":
        prefs = _load_prefs()
        region = detect_region()
        cif, source = get_cif(region)
        size_bytes = HISTORY_LOG.stat().st_size if HISTORY_LOG.exists() else 0
        print(f"statusline:  {'on' if prefs.get('statusline_enabled', True) else 'off'}")
        print(f"region:      {region}")
        print(f"CIF:         {cif*1000:.1f} g/kWh  via {source}  "
              f"(mostly {dominant_marginal_fuel(region)})")
        print(f"batch:       {_batch_size()}  (paper calibrated at "
              f"{BATCH_SIZE_CALIBRATION})")
        print(f"history:     {HISTORY_LOG}  ({size_bytes:,} bytes)")
        print(f"prefs file:  {PREFS_FILE}")
    elif sub == "reset":
        if HISTORY_LOG.exists():
            HISTORY_LOG.unlink()
            print(f"cleared {HISTORY_LOG}")
        else:
            print("no history to clear")
    elif sub == "compact":
        before, after = _compact_history()
        print(f"compacted history: {before} → {after} records "
              f"({before - after} dropped, last {HISTORY_K_PER_SESSION} per session kept)")
    else:
        sys.stderr.write(
            f"unknown /eco subcommand: {sub!r}\n"
            f"usage: /eco [report|on|off|status|reset|compact]\n"
        )
        sys.exit(2)


def cmd_report():
    # Self-maintain: trim to last K per session_id before reading. Atomic.
    _compact_history()

    if not HISTORY_LOG.exists() or HISTORY_LOG.stat().st_size == 0:
        print("No history yet. Run a session with the Stop hook installed.")
        return
    # Dedupe by session_id: the Stop hook fires after each assistant turn
    # and writes the CUMULATIVE session total to history each time. If we
    # summed across records we'd triangular-overcount (a 100-turn session
    # would show as 100+99+…+1 = 5,050 turns). Keep only the latest record
    # per session — that's the final cumulative state for that session.
    # Records without a session_id (e.g., legacy or test data) keyed by
    # their file position so each one counts once.
    latest_per_session = {}
    with HISTORY_LOG.open() as f:
        for i, line in enumerate(f):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = rec.get("session_id") or f"__no_session_id__{i}"
            latest_per_session[sid] = rec

    daily = {}
    by_model = {}
    grand = {"energy_wh": 0.0, "co2_g": 0.0, "co2_g_operational": 0.0,
             "co2_g_embodied": 0.0, "water_ml": 0.0, "turns": 0, "sessions": 0}
    accum_keys = ("energy_wh", "co2_g", "co2_g_operational", "co2_g_embodied", "water_ml")
    for rec in latest_per_session.values():
        day = (rec.get("ts") or "")[:10]
        s = rec.get("summary", {})
        # Backfill for v0.2 records that lack the operational/embodied split:
        # treat all co2_g as operational, none embodied.
        if "co2_g_operational" not in s and "co2_g" in s:
            s = dict(s, co2_g_operational=s["co2_g"], co2_g_embodied=0.0)
        d = daily.setdefault(day, {k: 0.0 for k in accum_keys} | {"turns": 0, "sessions": 0})
        for k in accum_keys:
            d[k] += s.get(k, 0.0)
            grand[k] += s.get(k, 0.0)
        d["turns"] += s.get("turns", 0)
        grand["turns"] += s.get("turns", 0)
        d["sessions"] += 1
        grand["sessions"] += 1
        for model, mi in rec.get("by_model", {}).items():
            if "co2_g_operational" not in mi and "co2_g" in mi:
                mi = dict(mi, co2_g_operational=mi["co2_g"], co2_g_embodied=0.0)
            bm = by_model.setdefault(model, {
                **{k: 0.0 for k in accum_keys},
                "tokens": {"in": 0, "out": 0, "cache_read": 0},
            })
            for k in accum_keys:
                bm[k] += mi.get(k, 0.0)
            tokens = mi.get("tokens") or {}
            for tk in ("in", "out", "cache_read"):
                bm["tokens"][tk] += tokens.get(tk, 0)

    show_analogies = _env_bool("LLMONBAR_ANALOGIES", True)

    print(f"{'date':12} {'sess':>5} {'turns':>6} {'energy':>11} {'CO₂':>10} {'H₂O':>10}")
    for day in sorted(daily):
        d = daily[day]
        print(f"{day:12} {d['sessions']:>5} {d['turns']:>6} "
              f"{d['energy_wh']:>8.2f} Wh {fmt_g(d['co2_g']):>10} {fmt_ml(d['water_ml']):>10}")
    print("-" * 64)
    print(f"{'total':12} {grand['sessions']:>5} {grand['turns']:>6} "
          f"{grand['energy_wh']:>8.2f} Wh {fmt_g(grand['co2_g']):>10} {fmt_ml(grand['water_ml']):>10}")
    if show_analogies and grand["co2_g"] > 0:
        pad = " " * 38
        print(f"{pad}{carbon_emoji(grand['co2_g'])}  {carbon_analogy(grand['co2_g'])}")
        if grand["co2_g_embodied"] > 0:
            em_pct = grand["co2_g_embodied"] / grand["co2_g"] * 100
            print(f"{pad}    operational: {fmt_g(grand['co2_g_operational'])} · "
                  f"embodied: {fmt_g(grand['co2_g_embodied'])} ({em_pct:.0f}%)")
        print(f"{pad}{water_emoji(grand['water_ml'])}  {water_analogy(grand['water_ml'])}")

    # Uncertainty bounds via cached scale-invariant ratios for the
    # currently-detected region. Sessions in history may span different
    # regions over time; this uses the *current* region's ratios as a
    # proxy, which is correct for the dominant case (steady-state same-
    # region usage) and acceptable for cross-region mixes.
    if grand["energy_wh"] > 0:
        region = detect_region()
        bounds = bounds_from_ratios(grand, region)
        print(f"\nuncertainty bounds (cached MC ratios, n={MC_DRAWS}, region={region}):")
        for label, key, fmt in (
            ("CO₂ total      ", "co2_g", fmt_g),
            ("CO₂ operational", "co2_g_operational", fmt_g),
            ("CO₂ embodied   ", "co2_g_embodied", fmt_g),
            ("H₂O            ", "water_ml", fmt_ml),
        ):
            b = bounds[key]
            print(f"  {label}  p10 {fmt(b['p10']):>8}  ·  p50 {fmt(b['p50']):>8}"
                  f"  ·  p90 {fmt(b['p90']):>8}")

    print("\nBy model:")
    for model in sorted(by_model, key=lambda m: by_model[m]["co2_g"], reverse=True):
        bm = by_model[model]
        toks = bm.get("tokens") or {}
        shares = token_energy_shares(
            toks.get("in", 0), toks.get("out", 0), toks.get("cache_read", 0)
        )
        if shares:
            split = (f"  (in {shares['in']*100:.0f}% · "
                     f"out {shares['out']*100:.0f}% · "
                     f"cache {shares['cache']*100:.0f}%)")
        else:
            split = ""
        print(f"  {model:35} {bm['energy_wh']:>8.2f} Wh  "
              f"{fmt_g(bm['co2_g']):>10}  {fmt_ml(bm['water_ml']):>10}{split}")

    print(f"\nData last refreshed {LAST_REFRESH} (next due {NEXT_DUE}). "
          f"See llmonbar.py header for refresh procedure.")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
USAGE = """\
LLMonBar — per-query carbon & water footprint for LLM sessions

usage:
  llmonbar statusline              # statusLine handler (reads JSON on stdin)
  llmonbar stop [--quiet]          # Stop-hook handler
  llmonbar report                  # aggregated report from history.jsonl
  llmonbar eco [SUBCMD]            # /eco slash-command dispatcher:
                                     #   report (default) | on | off | status
                                     #   | reset | compact
  llmonbar region [--refresh]      # show detected serving-region guess
  llmonbar cif [--refresh]         # show grid CIF + source for current region

env:
  LLMONBAR_EMOJI=0           disable emoji in statusline
  LLMONBAR_ANALOGIES=0       disable text analogies in stop/report
  LLMONBAR_BATCH_SIZE=N      override assumed production batch size
                               (default 32; paper measured at 8)
  LLMONBAR_LIVE_CIF          off|auto|electricitymaps|watttime  (default auto)
  ELECTRICITYMAPS_API_KEY      enable live CIF via ElectricityMaps
  WATTTIME_USERNAME / _PASSWORD  enable live CIF via WattTime (v0.3+, US-only)
"""


def main(argv):
    if len(argv) < 2:
        sys.stderr.write(USAGE)
        sys.exit(2)
    cmd = argv[1]
    rest = argv[2:]
    if cmd == "statusline":
        cmd_statusline()
    elif cmd == "stop":
        cmd_stop(quiet="--quiet" in rest)
    elif cmd == "report":
        cmd_report()
    elif cmd == "eco":
        cmd_eco(rest)
    elif cmd == "region":
        rec = detect_region(force_refresh="--refresh" in rest, verbose=True)
        if isinstance(rec, dict):
            print(f"{rec['region']}  ({rec['source']}; {rec.get('detail', {})})")
        else:
            print(rec)
    elif cmd == "cif":
        if "--refresh" in rest:
            for p in CACHE_DIR.glob("cif-*.json"):
                try:
                    p.unlink()
                except OSError:
                    pass
        region = detect_region()
        cif, source = get_cif(region)
        print(f"region={region}  CIF={cif*1000:.1f} gCO₂/kWh  source={source}")
    else:
        sys.stderr.write(USAGE)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv)
