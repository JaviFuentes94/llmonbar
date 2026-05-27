#!/usr/bin/env python3
"""
Tests for llmonbar.

Stdlib only (matches the script's no-dependencies stance). Run with:

    python3 -m unittest test_claude_eco.py -v

The bulk of the suite pins the *math* and *data* layer — formatter
output, transcript parsing, fuel-mix arithmetic, tier classification,
batch-size scaling. We don't test network paths (ElectricityMaps, IP
geolocation) since those are best-effort fallback paths. We don't test
exact emoji rendering since that's terminal-dependent.

If a data-table refresh changes a pinned numeric value (e.g. a
marginal_cif assertion), that's a *feature* — the test forces you to
acknowledge the change consciously rather than letting numbers drift
silently. Update the assertion when you update the table.
"""

import importlib.util
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path


# llmonbar.py has a hyphen in the filename, which makes it un-importable
# as a normal module. Load via importlib.
_SPEC = importlib.util.spec_from_file_location(
    "claude_eco", Path(__file__).parent / "llmonbar.py"
)
eco = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(eco)


def _clear_batch_env():
    os.environ.pop("LLMONBAR_BATCH_SIZE", None)


# ---------------------------------------------------------------------------
# Data-table invariants: catch human errors during refresh (typos, missing
# entries, mismatched tables). Most likely failures live here.
# ---------------------------------------------------------------------------
class DataInvariantsTest(unittest.TestCase):
    def test_fuel_mix_shares_sum_to_one(self):
        for region, mix in eco.AI_MARGINAL_FUEL_MIX.items():
            total = sum(mix.values())
            self.assertAlmostEqual(
                total, 1.0, delta=0.01,
                msg=f"{region} fuel mix sums to {total:.3f}, expected ≈1.0",
            )

    def test_every_fuel_in_mix_has_cif_entry(self):
        for region, mix in eco.AI_MARGINAL_FUEL_MIX.items():
            for fuel in mix:
                self.assertIn(
                    fuel, eco.FUEL_CIF_G_PER_KWH,
                    msg=f"{region} uses '{fuel}' but FUEL_CIF_G_PER_KWH lacks it",
                )

    def test_every_fuel_in_mix_has_wue_entry(self):
        for region, mix in eco.AI_MARGINAL_FUEL_MIX.items():
            for fuel in mix:
                self.assertIn(
                    fuel, eco.FUEL_WUE_SOURCE_L_PER_KWH,
                    msg=f"{region} uses '{fuel}' but FUEL_WUE_SOURCE_L_PER_KWH lacks it",
                )

    def test_every_fuel_mix_region_has_region_defaults(self):
        for region in eco.AI_MARGINAL_FUEL_MIX:
            self.assertIn(
                region, eco.REGION_DEFAULTS,
                msg=f"{region} in AI_MARGINAL_FUEL_MIX but not REGION_DEFAULTS",
            )

    def test_geo_map_only_references_known_regions(self):
        for key, region in eco.GEO_TO_REGION.items():
            self.assertIn(
                region, eco.REGION_DEFAULTS,
                msg=f"GEO_TO_REGION[{key}]={region} not in REGION_DEFAULTS",
            )

    def test_em_zone_keys_are_known_regions(self):
        for region in eco.EM_ZONE:
            self.assertIn(region, eco.REGION_DEFAULTS,
                          msg=f"EM_ZONE has {region} but it's not in REGION_DEFAULTS")

    def test_default_region_exists(self):
        self.assertIn(eco.DEFAULT_REGION, eco.REGION_DEFAULTS)
        self.assertIn(eco.DEFAULT_REGION, eco.AI_MARGINAL_FUEL_MIX)

    def test_refresh_dates_valid_and_ordered(self):
        last = date.fromisoformat(eco.LAST_REFRESH)
        nxt = date.fromisoformat(eco.NEXT_DUE)
        self.assertLess(last, nxt, "NEXT_DUE must be after LAST_REFRESH")

    def test_tier_table_complete(self):
        # Every tier used in MODEL_TIER must exist in TIER_OUTPUT_WH.
        for _prefix, tier in eco.MODEL_TIER:
            self.assertIn(tier, eco.TIER_OUTPUT_WH,
                          msg=f"MODEL_TIER references unknown tier '{tier}'")


# ---------------------------------------------------------------------------
# Numerical correctness: pins headline numbers so refactors / typos can't
# silently shift them.
# ---------------------------------------------------------------------------
class NumericalCorrectnessTest(unittest.TestCase):
    def setUp(self):
        _clear_batch_env()

    def test_marginal_cif_us_east_1(self):
        # 0.40×400 + 0.25×600 + 0.05×820 + 0.08×12 + 0.12×40 + 0.08×15 + 0.02×24
        # = 358.44 g/kWh = 0.3584 kg/kWh
        self.assertAlmostEqual(eco.marginal_cif("us-east-1"), 0.3584, places=3)

    def test_marginal_cif_us_west_2_is_clean(self):
        self.assertAlmostEqual(eco.marginal_cif("us-west-2"), 0.1089, places=3)

    def test_marginal_cif_eu_west_1_wind_dominated(self):
        self.assertAlmostEqual(eco.marginal_cif("eu-west-1"), 0.1255, places=3)

    def test_marginal_wue_source_gas_heavy_low(self):
        # Gas-heavy mix should produce ~1 L/kWh source water
        self.assertAlmostEqual(eco.marginal_wue_source("us-east-1"), 1.00, places=2)

    def test_marginal_wue_source_hydro_high(self):
        # Hydro-dominant mix exposes our 17 L/kWh hydro choice
        self.assertGreater(
            eco.marginal_wue_source("us-west-2"), 5.0,
            "Oregon should have high WUE from hydro reservoir evaporation",
        )

    def test_arxiv_paper_calibration_claude_sonnet(self):
        # arXiv:2505.09598 reports 0.836 Wh per Claude-3.7 Sonnet query
        # at 100-in / 300-out tokens, B=8. Our TIER_OUTPUT_WH is
        # calibrated to reproduce this when batching matches the paper.
        os.environ["LLMONBAR_BATCH_SIZE"] = "8"
        try:
            wh = eco.energy_wh("claude-3-7-sonnet-20250219", 100, 300)
            self.assertAlmostEqual(
                wh, 0.836, delta=0.02,
                msg=f"Expected ≈0.836 Wh per arXiv:2505.09598, got {wh:.4f}",
            )
        finally:
            _clear_batch_env()

    def test_impact_returns_complete_record(self):
        result = eco.impact(1.0, "us-east-1")
        for k in ("energy_wh", "co2_g", "co2_g_operational",
                  "co2_g_embodied", "water_ml", "region", "pue",
                  "cif_kgco2_per_kwh", "dominant_fuel"):
            self.assertIn(k, result, f"impact() missing field '{k}'")

    def test_impact_total_co2_equals_operational_plus_embodied(self):
        result = eco.impact(10.0, "us-east-1")
        self.assertAlmostEqual(
            result["co2_g"],
            result["co2_g_operational"] + result["co2_g_embodied"],
            places=6,
        )

    def test_impact_all_outputs_nonnegative(self):
        result = eco.impact(10.0, "us-east-1")
        for k in ("co2_g", "co2_g_operational", "co2_g_embodied", "water_ml"):
            self.assertGreaterEqual(result[k], 0, f"{k} should be ≥ 0")

    def test_impact_unknown_region_falls_back_cleanly(self):
        # Should not raise; should produce a defensible result.
        result = eco.impact(1.0, "atlantis-1")
        self.assertGreater(result["co2_g"], 0)
        self.assertGreater(result["water_ml"], 0)

    def test_impact_cif_override_is_respected(self):
        # Passing an explicit CIF should override marginal_cif.
        normal = eco.impact(1.0, "us-east-1")
        overridden = eco.impact(1.0, "us-east-1", cif_kgco2=0.1)
        self.assertLess(overridden["co2_g_operational"], normal["co2_g_operational"])


# ---------------------------------------------------------------------------
# Batch-size scaling: the load-bearing claim of our methodology section.
# ---------------------------------------------------------------------------
class BatchScalingTest(unittest.TestCase):
    def setUp(self):
        _clear_batch_env()

    def tearDown(self):
        _clear_batch_env()

    def test_factor_at_paper_calibration(self):
        os.environ["LLMONBAR_BATCH_SIZE"] = "8"
        self.assertAlmostEqual(eco._batch_size_factor(), 1.0)

    def test_factor_at_default_is_quarter(self):
        # Default 32, calibration 8 → factor 8/32 = 0.25
        self.assertAlmostEqual(eco._batch_size_factor(), 0.25)

    def test_factor_at_aggressive_batching(self):
        os.environ["LLMONBAR_BATCH_SIZE"] = "64"
        self.assertAlmostEqual(eco._batch_size_factor(), 0.125)

    def test_invalid_value_falls_back_to_default(self):
        os.environ["LLMONBAR_BATCH_SIZE"] = "bogus"
        self.assertEqual(eco._batch_size(), eco.BATCH_SIZE_DEFAULT)

    def test_zero_falls_back_to_default(self):
        os.environ["LLMONBAR_BATCH_SIZE"] = "0"
        self.assertEqual(eco._batch_size(), eco.BATCH_SIZE_DEFAULT)

    def test_embodied_ratio_is_robust_to_batch_size(self):
        # README load-bearing claim: embodied/total ratio is invariant
        # to batch size at a given region. Verify across 5 batch sizes.
        ratios = []
        for b in (8, 16, 32, 64, 128):
            os.environ["LLMONBAR_BATCH_SIZE"] = str(b)
            wh = eco.energy_wh("claude-3-7-sonnet", 1000, 5000)
            result = eco.impact(wh, "us-east-1")
            ratios.append(result["co2_g_embodied"] / result["co2_g"])
        # All ratios should be equal (within floating-point tolerance)
        for r in ratios[1:]:
            self.assertAlmostEqual(r, ratios[0], places=6)
        # And the value itself should be ~5% (the README's claim)
        self.assertAlmostEqual(ratios[0], 0.047, delta=0.005)


# ---------------------------------------------------------------------------
# Tier classification: known models map to expected tiers.
# ---------------------------------------------------------------------------
class TierClassificationSourceTest(unittest.TestCase):
    """The (tier, source) pair drives the unknown-model warning in
    cmd_stop. Pin all three source paths."""

    def test_exact_match_for_curated_model(self):
        tier, source = eco.tier_classification("claude-3-7-sonnet-20250219")
        self.assertEqual(source, "exact")
        self.assertEqual(tier, "large")

    def test_family_heuristic_for_novel_anthropic_model(self):
        tier, source = eco.tier_classification("claude-opus-99-future")
        self.assertEqual(source, "family")
        self.assertEqual(tier, "large")

    def test_family_heuristic_for_haiku_variant(self):
        tier, source = eco.tier_classification("anthropic-haiku-experimental")
        self.assertEqual(source, "family")
        self.assertEqual(tier, "small")

    def test_fallback_for_fully_unknown(self):
        tier, source = eco.tier_classification("acme-llm-9000")
        self.assertEqual(source, "fallback")
        self.assertEqual(tier, "medium")

    def test_empty_string_falls_back(self):
        tier, source = eco.tier_classification("")
        self.assertEqual(source, "fallback")


class TierClassificationTest(unittest.TestCase):
    def test_known_models_get_expected_tiers(self):
        cases = {
            "claude-haiku-4-5-20251001":     "small",
            "claude-3-haiku-20240307":       "small",
            "claude-3-5-haiku":              "small",
            "claude-3-sonnet":               "medium",
            "claude-3-7-sonnet-20250219":    "large",
            "claude-sonnet-4-6":             "large",
            "claude-opus-4-7-20251001":      "large",
            "gpt-4.1-nano":                  "nano",
            "gpt-4o-mini":                   "small",
            "gpt-4o":                        "medium",
            "o1":                            "reasoning",
            "o3":                            "reasoning",
            "o3-mini":                       "reasoning",
            "deepseek-r1-distill":           "reasoning_xl",
        }
        for model, expected in cases.items():
            self.assertEqual(
                eco.tier_for(model), expected,
                msg=f"{model} should map to tier '{expected}'",
            )

    def test_unknown_model_falls_back_to_a_valid_tier(self):
        tier = eco.tier_for("acme-model-9000-thinking")
        self.assertIn(tier, eco.TIER_OUTPUT_WH)

    def test_empty_string_does_not_crash(self):
        tier = eco.tier_for("")
        self.assertIn(tier, eco.TIER_OUTPUT_WH)


# ---------------------------------------------------------------------------
# Transcript parsing: real transcripts have noise. Don't crash on it.
# ---------------------------------------------------------------------------
class TranscriptParsingTest(unittest.TestCase):
    def _write_jsonl(self, lines):
        f = tempfile.NamedTemporaryFile(
            mode="w", suffix=".jsonl", delete=False, encoding="utf-8",
        )
        for line in lines:
            f.write(json.dumps(line) + "\n")
        f.close()
        return f.name

    def test_aggregates_across_assistant_turns(self):
        path = self._write_jsonl([
            {"message": {"role": "user", "content": "hi"}},
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {"input_tokens": 10, "output_tokens": 50}}},
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {"input_tokens": 20, "output_tokens": 100}}},
        ])
        try:
            t = eco.parse_transcript(path)
            self.assertEqual(t["turns"], 2)
            self.assertEqual(t["in"], 30)
            self.assertEqual(t["out"], 150)
        finally:
            os.unlink(path)

    def test_skips_non_assistant_messages(self):
        path = self._write_jsonl([
            {"message": {"role": "user", "content": "hi"}},
            {"message": {"role": "system", "content": "boot"}},
        ])
        try:
            t = eco.parse_transcript(path)
            self.assertEqual(t["turns"], 0)
        finally:
            os.unlink(path)

    def test_handles_missing_usage_fields(self):
        path = self._write_jsonl([
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {}}},  # empty usage dict
        ])
        try:
            t = eco.parse_transcript(path)
            self.assertEqual(t["turns"], 1)
            self.assertEqual(t["in"], 0)
            self.assertEqual(t["out"], 0)
        finally:
            os.unlink(path)

    def test_skips_malformed_jsonl_lines(self):
        f = tempfile.NamedTemporaryFile(
            mode="w", suffix=".jsonl", delete=False, encoding="utf-8",
        )
        f.write('{"message":{"role":"assistant","model":"claude-3-7-sonnet",'
                '"usage":{"input_tokens":10,"output_tokens":50}}}\n')
        f.write("this is not json at all\n")
        f.write('{"message":{"role":"assistant","model":"claude-3-7-sonnet",'
                '"usage":{"input_tokens":5,"output_tokens":30}}}\n')
        f.close()
        try:
            t = eco.parse_transcript(f.name)
            self.assertEqual(t["turns"], 2)  # malformed line skipped
            self.assertEqual(t["out"], 80)
        finally:
            os.unlink(f.name)

    def test_missing_file_returns_zero_totals(self):
        t = eco.parse_transcript("/tmp/nonexistent-llmonbar-test-file.jsonl")
        self.assertEqual(t["turns"], 0)
        self.assertEqual(t["in"], 0)
        self.assertEqual(t["out"], 0)

    def test_synthetic_messages_are_filtered(self):
        # Claude Code injects messages tagged model="<synthetic>" for
        # client-side API errors / capacity failures. They have zero
        # usage and shouldn't show up in turn counts or by_model.
        path = self._write_jsonl([
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {"input_tokens": 50, "output_tokens": 200}}},
            {"message": {"role": "assistant", "model": "<synthetic>",
                         "usage": {"input_tokens": 0, "output_tokens": 0}}},
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {"input_tokens": 30, "output_tokens": 100}}},
        ])
        try:
            t = eco.parse_transcript(path)
            self.assertEqual(t["turns"], 2, "should count only real-model turns")
            self.assertNotIn("<synthetic>", t["model_tokens"],
                msg="<synthetic> should not appear in by-model breakdown")
            self.assertIn("claude-3-7-sonnet", t["model_tokens"])
        finally:
            os.unlink(path)

    def test_cache_read_tokens_aggregated_separately(self):
        path = self._write_jsonl([
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {"input_tokens": 100, "output_tokens": 500,
                                   "cache_read_input_tokens": 1500}}},
        ])
        try:
            t = eco.parse_transcript(path)
            self.assertEqual(t["cache_read"], 1500)
        finally:
            os.unlink(path)


class SubAgentTranscriptTest(unittest.TestCase):
    """Claude Code launches sub-agents (Explore, general-purpose, etc.) via
    the Agent tool. Their transcripts live in <session_id>/subagents/
    next to the parent .jsonl, with the same envelope shape. The parser
    must fold them into the session's totals — otherwise we undercount
    agentic sessions by 20-500%+ (most token usage lives in sub-agents).

    Sets up a parent + sub-agent transcript pair on disk in the layout
    Claude Code actually produces."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project_dir = Path(self._tmp.name)
        self.session_id = "5b55bb30-94ec-46d6-8428-78ba168b897f"
        self.parent_path = self.project_dir / f"{self.session_id}.jsonl"
        self.subagents_dir = self.project_dir / self.session_id / "subagents"
        self.subagents_dir.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, path, records):
        with open(path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_subagent_tokens_fold_into_parent_totals(self):
        # Parent: opus, 100/300 tokens
        self._write(self.parent_path, [
            {"message": {"role": "user", "content": "do thing"}},
            {"message": {"role": "assistant", "model": "claude-opus-4-7",
                         "usage": {"input_tokens": 100, "output_tokens": 300,
                                   "cache_read_input_tokens": 0}}},
        ])
        # Sub-agent 1 (Explore on Haiku): 4000 cache_read, 50/200 fresh tokens
        self._write(self.subagents_dir / "agent-aaa.jsonl", [
            {"message": {"role": "assistant", "model": "claude-haiku-4-5",
                         "usage": {"input_tokens": 50, "output_tokens": 200,
                                   "cache_read_input_tokens": 4000}}},
        ])
        # Sub-agent 2 (general-purpose on Sonnet)
        self._write(self.subagents_dir / "agent-bbb.jsonl", [
            {"message": {"role": "assistant", "model": "claude-3-7-sonnet",
                         "usage": {"input_tokens": 200, "output_tokens": 800,
                                   "cache_read_input_tokens": 12000}}},
        ])

        t = eco.parse_transcript(str(self.parent_path))
        self.assertEqual(t["turns"], 3)  # 1 parent + 2 sub-agents
        self.assertEqual(t["in"],  100 + 50 + 200)
        self.assertEqual(t["out"], 300 + 200 + 800)
        self.assertEqual(t["cache_read"], 4000 + 12000)
        self.assertSetEqual(
            set(t["model_tokens"].keys()),
            {"claude-opus-4-7", "claude-haiku-4-5", "claude-3-7-sonnet"},
        )

    def test_no_subagents_dir_is_fine(self):
        # Parent only, no subagents/ dir at all — should just return parent totals
        self._write(self.parent_path, [
            {"message": {"role": "assistant", "model": "claude-opus-4-7",
                         "usage": {"input_tokens": 10, "output_tokens": 50}}},
        ])
        # Note: we created the subagents/ dir in setUp; remove it
        import shutil
        shutil.rmtree(self.subagents_dir.parent)

        t = eco.parse_transcript(str(self.parent_path))
        self.assertEqual(t["turns"], 1)
        self.assertEqual(t["out"], 50)

    def test_empty_subagents_dir_is_fine(self):
        # Parent + empty subagents/ — should not crash, just match parent totals
        self._write(self.parent_path, [
            {"message": {"role": "assistant", "model": "claude-opus-4-7",
                         "usage": {"input_tokens": 10, "output_tokens": 50}}},
        ])
        t = eco.parse_transcript(str(self.parent_path))
        self.assertEqual(t["turns"], 1)
        self.assertEqual(t["out"], 50)

    def test_subagent_synthetic_messages_also_filtered(self):
        # Same <synthetic> filter applies inside sub-agent transcripts
        self._write(self.parent_path, [
            {"message": {"role": "assistant", "model": "claude-opus-4-7",
                         "usage": {"input_tokens": 10, "output_tokens": 50}}},
        ])
        self._write(self.subagents_dir / "agent-aaa.jsonl", [
            {"message": {"role": "assistant", "model": "claude-haiku-4-5",
                         "usage": {"input_tokens": 20, "output_tokens": 100}}},
            {"message": {"role": "assistant", "model": "<synthetic>",
                         "usage": {"input_tokens": 0, "output_tokens": 0}}},
        ])
        t = eco.parse_transcript(str(self.parent_path))
        # 2 real turns (parent + 1 sub-agent), <synthetic> skipped
        self.assertEqual(t["turns"], 2)
        self.assertNotIn("<synthetic>", t["model_tokens"])


# ---------------------------------------------------------------------------
# Token energy share annotations.
# ---------------------------------------------------------------------------
class TokenEnergySharesTest(unittest.TestCase):
    """Drives the annotations on the tokens line in the stop summary and
    the per-model rows in /eco report. Each share reflects its
    weight × count contribution; sums to 1.0 when nonzero."""

    def test_output_heavy_session(self):
        # 100 in, 1000 out, 0 cache → output dominates
        s = eco.token_energy_shares(100, 1000, 0)
        # input_weight = 100 * 0.10 = 10; output = 1000; total = 1010
        self.assertAlmostEqual(s["in"], 10 / 1010, places=4)
        self.assertAlmostEqual(s["out"], 1000 / 1010, places=4)
        self.assertEqual(s["cache"], 0.0)

    def test_input_heavy_session(self):
        # 10000 in, 100 out, 0 cache → input share rises
        s = eco.token_energy_shares(10000, 100, 0)
        # in_weight = 10000 * 0.10 = 1000; out = 100; total = 1100
        self.assertAlmostEqual(s["in"], 1000 / 1100, places=3)
        self.assertAlmostEqual(s["out"], 100 / 1100, places=3)

    def test_cache_share_uses_doubly_discounted_weight(self):
        # 100 in, 100 out, 1000 cache_read.
        # cache_weight = 1000 * 0.10 * 0.10 = 10 (per token: 1% of output)
        s = eco.token_energy_shares(100, 100, 1000)
        # in=10, out=100, cache=10 → total 120
        self.assertAlmostEqual(s["in"], 10 / 120, places=3)
        self.assertAlmostEqual(s["out"], 100 / 120, places=3)
        self.assertAlmostEqual(s["cache"], 10 / 120, places=3)

    def test_shares_sum_to_one(self):
        s = eco.token_energy_shares(500, 700, 1200)
        self.assertAlmostEqual(sum(s.values()), 1.0, places=6)

    def test_zero_tokens_returns_none(self):
        self.assertIsNone(eco.token_energy_shares(0, 0, 0))


# ---------------------------------------------------------------------------
# Formatter edge cases.
# ---------------------------------------------------------------------------
class FormatterTest(unittest.TestCase):
    def test_fmt_ml_sub_milliliter(self):
        self.assertEqual(eco.fmt_ml(0.3), "<1mL")

    def test_fmt_ml_single_digit(self):
        self.assertEqual(eco.fmt_ml(7.2), "7.2mL")

    def test_fmt_ml_two_digit(self):
        self.assertEqual(eco.fmt_ml(82), "82mL")

    def test_fmt_ml_kilolit_boundary(self):
        self.assertEqual(eco.fmt_ml(1000), "1.00L")

    def test_fmt_ml_liters(self):
        self.assertEqual(eco.fmt_ml(2500), "2.50L")

    def test_fmt_g_milligrams(self):
        self.assertEqual(eco.fmt_g(0.5), "500mg")

    def test_fmt_g_grams(self):
        self.assertEqual(eco.fmt_g(8.92), "8.92g")

    def test_fmt_g_kilograms(self):
        self.assertEqual(eco.fmt_g(1500), "1.50kg")


# ---------------------------------------------------------------------------
# Carbon-mode ladder: pin a couple of boundary mappings so refactors of
# the ladder don't silently break the at-a-glance signal.
# ---------------------------------------------------------------------------
class CarbonLadderTest(unittest.TestCase):
    def test_zero_emits_sparkle(self):
        self.assertEqual(eco.carbon_emoji(0), "✨")

    def test_tiny_value_is_bike(self):
        # Below 5 g/km falls into the bike bucket
        self.assertEqual(eco.carbon_emoji(0.5), "🚲")

    def test_just_above_semi_truck_threshold(self):
        # Between semi (870) and diesel train (3000) → semi-truck
        self.assertEqual(eco.carbon_emoji(1000), "🚛")

    def test_above_diesel_train_threshold(self):
        self.assertEqual(eco.carbon_emoji(5000), "🚂")


# ---------------------------------------------------------------------------
# History backfill: aggregator must handle v0.2 records (no embodied
# split) alongside v0.3+ records without inflating historical totals.
# ---------------------------------------------------------------------------
class HistoryBackfillTest(unittest.TestCase):
    def test_v02_record_treated_as_100pct_operational(self):
        v02_summary = {
            "co2_g": 5.0, "energy_wh": 10.0,
            "water_ml": 50.0, "turns": 3,
        }
        # This is the backfill expression cmd_report applies:
        if "co2_g_operational" not in v02_summary and "co2_g" in v02_summary:
            v02_summary = dict(
                v02_summary,
                co2_g_operational=v02_summary["co2_g"],
                co2_g_embodied=0.0,
            )
        self.assertEqual(v02_summary["co2_g_operational"], 5.0)
        self.assertEqual(v02_summary["co2_g_embodied"], 0.0)
        self.assertEqual(v02_summary["co2_g"], 5.0)


class ScaleInvariantRatiosTest(unittest.TestCase):
    """The cached ratios approach replaces per-turn MC. Bounds shown in
    stop summary = current cumulative × cached ratios. Tests verify the
    cache + fingerprint invalidation behavior."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_cache_dir = eco.CACHE_DIR
        self._orig_ratios = eco.MC_RATIOS_CACHE
        eco.CACHE_DIR = Path(self._tmp.name)
        eco.MC_RATIOS_CACHE = eco.CACHE_DIR / "mc-ratios.json"
        eco.MC_RNG.seed(42)

    def tearDown(self):
        eco.CACHE_DIR = self._orig_cache_dir
        eco.MC_RATIOS_CACHE = self._orig_ratios
        self._tmp.cleanup()

    def test_ratios_have_expected_shape(self):
        r = eco.get_region_ratios("us-east-1")
        for metric in ("co2_g", "co2_g_operational", "co2_g_embodied", "water_ml"):
            self.assertIn(metric, r)
            self.assertIn("lo", r[metric])
            self.assertIn("hi", r[metric])
            # lo < 1 < hi for any sane MC distribution
            self.assertLess(r[metric]["lo"], 1.0)
            self.assertGreater(r[metric]["hi"], 1.0)

    def test_ratios_persist_to_cache(self):
        eco.get_region_ratios("us-east-1")
        self.assertTrue(eco.MC_RATIOS_CACHE.exists())
        data = json.loads(eco.MC_RATIOS_CACHE.read_text())
        self.assertIn("us-east-1", data["by_region"])
        self.assertIn("fingerprint", data["by_region"]["us-east-1"])

    def test_ratios_reused_from_cache_without_recompute(self):
        r1 = eco.get_region_ratios("us-east-1")
        # Tamper with RNG to detect any recompute
        eco.MC_RNG.seed(999)
        r2 = eco.get_region_ratios("us-east-1")
        self.assertEqual(r1, r2)

    def test_fingerprint_change_invalidates_cache(self):
        eco.get_region_ratios("us-east-1")
        # Mutate the methodology constant and confirm cache regenerates
        old_emb = eco.EMBODIED_CO2_G_PER_WH
        try:
            eco.EMBODIED_CO2_G_PER_WH = old_emb * 2.0
            data_before = json.loads(eco.MC_RATIOS_CACHE.read_text())
            fp_before = data_before["by_region"]["us-east-1"]["fingerprint"]
            eco.get_region_ratios("us-east-1")
            data_after = json.loads(eco.MC_RATIOS_CACHE.read_text())
            fp_after = data_after["by_region"]["us-east-1"]["fingerprint"]
            self.assertNotEqual(fp_before, fp_after,
                msg="fingerprint should change when methodology constant changes")
        finally:
            eco.EMBODIED_CO2_G_PER_WH = old_emb

    def test_bounds_scale_linearly_with_input(self):
        small = eco.bounds_from_ratios(
            {"co2_g": 1.0, "co2_g_operational": 0.95, "co2_g_embodied": 0.05,
             "water_ml": 3.0, "energy_wh": 1.0},
            "us-east-1",
        )
        big = eco.bounds_from_ratios(
            {"co2_g": 10.0, "co2_g_operational": 9.5, "co2_g_embodied": 0.5,
             "water_ml": 30.0, "energy_wh": 10.0},
            "us-east-1",
        )
        for metric in ("co2_g", "water_ml"):
            for p in ("p10", "p50", "p90"):
                self.assertAlmostEqual(big[metric][p] / small[metric][p], 10.0, places=4)

    def test_zero_input_gives_zero_bounds(self):
        out = eco.bounds_from_ratios(
            {"co2_g": 0.0, "co2_g_operational": 0.0, "co2_g_embodied": 0.0,
             "water_ml": 0.0, "energy_wh": 0.0},
            "us-east-1",
        )
        for metric in ("co2_g", "water_ml"):
            self.assertEqual(out[metric]["p10"], 0.0)
            self.assertEqual(out[metric]["p90"], 0.0)


class CompactHistoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_history = eco.HISTORY_LOG
        eco.HISTORY_LOG = Path(self._tmp.name) / "history.jsonl"

    def tearDown(self):
        eco.HISTORY_LOG = self._orig_history
        self._tmp.cleanup()

    def _write_records(self, records):
        with eco.HISTORY_LOG.open("w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_compact_keeps_last_k_per_session(self):
        # 8 records for one session, 3 records for another
        records = (
            [{"session_id": "long", "summary": {"turns": i}} for i in range(1, 9)]
            + [{"session_id": "short", "summary": {"turns": i}} for i in range(1, 4)]
        )
        self._write_records(records)
        before, after = eco._compact_history(k=5)
        self.assertEqual(before, 11)
        # 5 kept from 'long' + 3 kept from 'short' = 8
        self.assertEqual(after, 8)
        # Verify the last-5 from 'long' are turns 4..8
        with eco.HISTORY_LOG.open() as f:
            kept = [json.loads(line) for line in f]
        long_turns = sorted(r["summary"]["turns"] for r in kept if r["session_id"] == "long")
        self.assertEqual(long_turns, [4, 5, 6, 7, 8])

    def test_compact_idempotent(self):
        records = [{"session_id": "s", "summary": {"turns": i}} for i in range(1, 4)]
        self._write_records(records)
        eco._compact_history(k=5)
        before, after = eco._compact_history(k=5)
        self.assertEqual(before, after)

    def test_compact_with_no_history_file(self):
        # Should not raise even when there's nothing to compact
        before, after = eco._compact_history(k=5)
        self.assertEqual(before, 0)
        self.assertEqual(after, 0)

    def test_compact_preserves_records_without_session_id(self):
        records = [
            {"summary": {"turns": 1}},  # no session_id (e.g., legacy)
            {"session_id": "s", "summary": {"turns": 1}},
            {"session_id": "s", "summary": {"turns": 2}},
        ]
        self._write_records(records)
        before, after = eco._compact_history(k=5)
        self.assertEqual(after, 3)  # all preserved (k=5 ≥ 2 per session)


class ReportDedupeTest(unittest.TestCase):
    """The Stop hook fires after every assistant turn and appends the
    cumulative session total. The report must dedupe by session_id and
    keep only the latest record — otherwise it triangular-overcounts."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = eco.HISTORY_LOG
        eco.HISTORY_LOG = Path(self._tmp.name) / "history.jsonl"

    def tearDown(self):
        eco.HISTORY_LOG = self._orig
        self._tmp.cleanup()

    def _write_history(self, records):
        with eco.HISTORY_LOG.open("w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_multiple_records_per_session_dedupe_to_latest(self):
        # Simulate a 5-turn session where the Stop hook fired 5 times,
        # each writing the cumulative total at that point.
        records = []
        for n in range(1, 6):
            records.append({
                "ts": f"2026-05-22T10:0{n}:00Z",
                "session_id": "real-session",
                "summary": {
                    "turns": n, "energy_wh": n * 1.0,
                    "co2_g": n * 0.4, "co2_g_operational": n * 0.38,
                    "co2_g_embodied": n * 0.02, "water_ml": n * 5.0,
                },
                "by_model": {},
            })
        self._write_history(records)

        # Capture output of cmd_report
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            eco.cmd_report()
        out = buf.getvalue()

        # Should show 5 turns total (the latest), NOT 1+2+3+4+5 = 15
        self.assertIn("5", out, "expected 5 turns, not the overcounted sum")
        self.assertNotIn(" 15 ", out, "should not have triangular-summed 15 turns")

    def test_distinct_sessions_aggregate_independently(self):
        # Two sessions with their own cumulative records; total should be
        # sum of each session's final state, not all records summed.
        records = [
            {"ts": "2026-05-22T10:01:00Z", "session_id": "a",
             "summary": {"turns": 1, "energy_wh": 1.0, "co2_g": 0.4,
                         "co2_g_operational": 0.38, "co2_g_embodied": 0.02,
                         "water_ml": 5.0},
             "by_model": {}},
            {"ts": "2026-05-22T10:02:00Z", "session_id": "a",
             "summary": {"turns": 3, "energy_wh": 3.0, "co2_g": 1.2,
                         "co2_g_operational": 1.14, "co2_g_embodied": 0.06,
                         "water_ml": 15.0},
             "by_model": {}},
            {"ts": "2026-05-22T10:03:00Z", "session_id": "b",
             "summary": {"turns": 2, "energy_wh": 2.0, "co2_g": 0.8,
                         "co2_g_operational": 0.76, "co2_g_embodied": 0.04,
                         "water_ml": 10.0},
             "by_model": {}},
        ]
        self._write_history(records)

        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            eco.cmd_report()
        out = buf.getvalue()
        # Expected: 3 (latest of a) + 2 (latest of b) = 5 turns
        self.assertRegex(out, r"total\s+2\s+5\s+",
            msg=f"expected 2 sessions / 5 turns in total row; got:\n{out}")


# ---------------------------------------------------------------------------
# Preferences round-trip: /eco on/off must persist correctly, and the
# statusline must respect the toggle without breaking the stdin pipe.
# ---------------------------------------------------------------------------
class PrefsTest(unittest.TestCase):
    def setUp(self):
        # Redirect prefs to a tempdir so the real ~/.cache file isn't touched.
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_cache = eco.CACHE_DIR
        self._orig_prefs = eco.PREFS_FILE
        self._orig_history = eco.HISTORY_LOG
        eco.CACHE_DIR = Path(self._tmp.name)
        eco.PREFS_FILE = eco.CACHE_DIR / "prefs.json"
        eco.HISTORY_LOG = eco.CACHE_DIR / "history.jsonl"

    def tearDown(self):
        eco.CACHE_DIR = self._orig_cache
        eco.PREFS_FILE = self._orig_prefs
        eco.HISTORY_LOG = self._orig_history
        self._tmp.cleanup()

    def test_default_statusline_is_on(self):
        # No prefs file written yet → default should be on
        self.assertTrue(eco._statusline_enabled())

    def test_prefs_round_trip(self):
        eco._save_prefs({"statusline_enabled": False})
        self.assertFalse(eco._statusline_enabled())
        eco._save_prefs({"statusline_enabled": True})
        self.assertTrue(eco._statusline_enabled())

    def test_corrupt_prefs_falls_back_to_defaults(self):
        eco.PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
        eco.PREFS_FILE.write_text("not valid json {{")
        # Should not raise; should default to on
        self.assertTrue(eco._statusline_enabled())

    def test_partial_prefs_keeps_defaults_for_missing_keys(self):
        # Writing only an unrelated key shouldn't break the toggle default
        eco._save_prefs({"some_future_pref": "abc"})
        self.assertTrue(eco._statusline_enabled())


# ---------------------------------------------------------------------------
# Monte Carlo uncertainty bounds: run once per Stop / report invocation,
# applied to the aggregate (not per call), with stable percentile bounds.
# ---------------------------------------------------------------------------
class PerModelDispatchTest(unittest.TestCase):
    """Per-model TTFT/TPS dispatch: when a model has MODEL_PERF data and
    isn't in a reasoning tier, energy_wh uses the perf formula. Otherwise
    falls back to TIER_OUTPUT_WH × tokens."""

    def setUp(self):
        os.environ.pop("LLMONBAR_BATCH_SIZE", None)
        os.environ["LLMONBAR_BATCH_SIZE"] = "8"  # paper calibration

    def tearDown(self):
        os.environ.pop("LLMONBAR_BATCH_SIZE", None)

    def test_lookup_finds_longest_matching_prefix(self):
        # claude-3-7-sonnet should match before claude-3-5-sonnet
        perf = eco._lookup_model_perf("claude-3-7-sonnet-20250219")
        self.assertIsNotNone(perf)
        self.assertEqual(perf, (1.17, 80))

    def test_lookup_returns_none_for_unknown_model(self):
        self.assertIsNone(eco._lookup_model_perf("acme-llm-9000"))

    def test_perf_path_reproduces_arxiv_calibration(self):
        # Sonnet 3.7 at 100/300 tokens, B=8: paper says 0.836 Wh
        wh = eco._energy_via_perf("claude-3-7-sonnet-20250219", 100, 300)
        self.assertAlmostEqual(wh, 0.836, delta=0.02,
            msg=f"perf path should match arXiv 0.836 Wh; got {wh}")

    def test_perf_path_disabled_for_reasoning_models(self):
        # Even if we added a reasoning model to MODEL_PERF, the perf path
        # would skip it because output_tokens undercounts internal reasoning.
        eco.MODEL_PERF["o3-experimental"] = (2.0, 30)  # temporary entry
        try:
            self.assertIsNone(eco._energy_via_perf("o3-experimental", 100, 300))
        finally:
            del eco.MODEL_PERF["o3-experimental"]

    def test_energy_wh_dispatches_to_perf_for_known_model(self):
        # Sonnet has perf data → perf path
        wh = eco.energy_wh("claude-3-7-sonnet-20250219", 100, 300)
        # Manually compute expected via perf
        ttft, tps = eco.MODEL_PERF["claude-3-7-sonnet"]
        power = eco.TIER_SYSTEM_POWER_W["large"]
        expected = (ttft + 300 / tps) * power / 3600 / 8
        self.assertAlmostEqual(wh, expected, places=4)

    def test_energy_wh_falls_back_to_tier_for_unknown(self):
        # acme-llm-9000 has no perf data → tier fallback (medium tier here)
        wh = eco.energy_wh("acme-llm-9000", 100, 300)
        e_out = eco.TIER_OUTPUT_WH["medium"]
        # raw × batch_size_factor (B=8 = 1.0)
        expected = (300 * e_out + 100 * e_out * 0.10) * 1.0
        self.assertAlmostEqual(wh, expected, places=4)

    def test_energy_wh_falls_back_for_reasoning_even_with_perf(self):
        # Reasoning models stay on tier-based regardless of perf data
        eco.MODEL_PERF["deepseek-r1-fake-entry"] = (3.0, 30)
        try:
            wh = eco.energy_wh("deepseek-r1-fake-entry", 100, 300)
            e_out = eco.TIER_OUTPUT_WH["reasoning_xl"]
            expected = (300 * e_out + 100 * e_out * 0.10) * 1.0
            self.assertAlmostEqual(wh, expected, places=4)
        finally:
            del eco.MODEL_PERF["deepseek-r1-fake-entry"]


class EmbodiedGPUMappingTest(unittest.TestCase):
    """Per-model GPU mapping: smaller-tier models use A100 embodied
    coefficient; larger-tier models use H100. Net effect on total carbon
    is small (~1%) but the architecture is correct."""

    def test_small_tier_uses_a100_coefficient(self):
        self.assertEqual(
            eco.embodied_coefficient_for("small"),
            eco.GPU_EMBODIED_G_PER_WH["A100"],
        )

    def test_large_tier_uses_h100_coefficient(self):
        self.assertEqual(
            eco.embodied_coefficient_for("large"),
            eco.GPU_EMBODIED_G_PER_WH["H100"],
        )

    def test_unknown_tier_defaults_safely(self):
        # No KeyError, returns a defensible default
        v = eco.embodied_coefficient_for("totally-unknown")
        self.assertGreater(v, 0)

    def test_impact_with_small_tier_has_lower_embodied(self):
        # Same energy, different tier → different embodied
        large = eco.impact(10.0, "us-east-1", tier="large")
        small = eco.impact(10.0, "us-east-1", tier="small")
        self.assertGreater(large["co2_g_embodied"], small["co2_g_embodied"])
        # Operational should be identical (CIF doesn't depend on GPU)
        self.assertAlmostEqual(large["co2_g_operational"],
                               small["co2_g_operational"], places=6)


class MonteCarloTest(unittest.TestCase):
    def setUp(self):
        # Seed the module RNG so tests are deterministic
        eco.MC_RNG.seed(42)

    def test_percentiles_on_known_input(self):
        # 100 values 1..100 → p10≈10.9, p50≈50.5, p90≈90.1
        p10, p50, p90 = eco._percentiles(list(range(1, 101)))
        self.assertAlmostEqual(p10, 10.9, places=1)
        self.assertAlmostEqual(p50, 50.5, places=1)
        self.assertAlmostEqual(p90, 90.1, places=1)

    def test_percentiles_handles_empty_list(self):
        self.assertEqual(eco._percentiles([]), (0.0, 0.0, 0.0))

    def test_sample_stays_within_profile_bounds(self):
        for key, (low, high) in eco.UNCERTAINTY_PROFILES.items():
            for _ in range(200):
                v = eco._sample(key)
                self.assertGreaterEqual(v, low,
                    msg=f"{key} sample {v} below low bound {low}")
                self.assertLessEqual(v, high,
                    msg=f"{key} sample {v} above high bound {high}")

    def test_mc_session_returns_expected_structure(self):
        out = eco.mc_session(1.0, "us-east-1", 0.358, n=100)
        for k in ("co2_g", "co2_g_operational", "co2_g_embodied", "water_ml"):
            self.assertIn(k, out)
            for p in ("p10", "p50", "p90"):
                self.assertIn(p, out[k])
        self.assertEqual(out["n_draws"], 100)

    def test_mc_percentiles_monotonic(self):
        out = eco.mc_session(10.0, "us-east-1", 0.358, n=500)
        for k in ("co2_g", "co2_g_operational", "co2_g_embodied", "water_ml"):
            self.assertLess(out[k]["p10"], out[k]["p50"],
                            msg=f"p10 not < p50 for {k}")
            self.assertLess(out[k]["p50"], out[k]["p90"],
                            msg=f"p50 not < p90 for {k}")

    def test_mc_median_close_to_point_estimate(self):
        # With log-uniform sampling around 1.0 and large N, the median
        # should land near the point-estimate output. Generous tolerance:
        # log-uniform of [0.5, 2.0] is centered at sqrt(2)/sqrt(0.5) = 2,
        # so median multiplier is sqrt(low * high), e.g. 1.0 for [0.5, 2.0].
        eco.MC_RNG.seed(0)
        point = eco.impact(10.0, "us-east-1")
        mc = eco.mc_session(10.0, "us-east-1", point["cif_kgco2_per_kwh"], n=2000)
        # Median should be within 20% of point estimate
        for k in ("co2_g", "co2_g_operational", "water_ml"):
            ratio = mc[k]["p50"] / point[k]
            self.assertGreater(ratio, 0.8, f"{k} median too low: {ratio:.2f}")
            self.assertLess(ratio, 1.2, f"{k} median too high: {ratio:.2f}")

    def test_mc_is_deterministic_with_seed(self):
        eco.MC_RNG.seed(123)
        a = eco.mc_session(5.0, "us-east-1", 0.358, n=200)
        eco.MC_RNG.seed(123)
        b = eco.mc_session(5.0, "us-east-1", 0.358, n=200)
        self.assertEqual(a, b)

    def test_mc_scales_linearly_with_input_energy(self):
        # Doubling input energy should ~double the percentile values
        # (energy_per_token multiplier is the same draw distribution).
        eco.MC_RNG.seed(1)
        small = eco.mc_session(1.0, "us-east-1", 0.358, n=1000)
        eco.MC_RNG.seed(1)
        big = eco.mc_session(2.0, "us-east-1", 0.358, n=1000)
        for k in ("co2_g", "water_ml"):
            for p in ("p10", "p50", "p90"):
                ratio = big[k][p] / small[k][p]
                self.assertAlmostEqual(ratio, 2.0, places=4,
                    msg=f"{k}.{p} scale ratio: {ratio}")


if __name__ == "__main__":
    unittest.main()
