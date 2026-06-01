# LLMonBar

Per-query **carbon and water footprint** for LLM sessions — ambient in your statusline, summarized at session end, aggregated across time via `/eco`.

LLMonBar currently ships as a Claude Code plugin (single Python file, stdlib only, drop it in and wire up via `~/.claude/settings.json`). The math layer is LLM-agnostic and the parser layer in `parsers/` is pluggable — adding Cursor / VS Code Copilot Chat / SDK-log integrations means writing a new parser module, not rewriting the methodology.

> **Status:** v0.4, estimation-grade. The point is to make scale and direction visible, not to be an audit-quality meter. Monte Carlo bounds (10,000 draws, scale-invariant ratios cached per region) are reported alongside point estimates so users can see actual uncertainty.

---

## Contents

- [Why](#why)
- [What it does](#what-it-does)
  - [Carbon emoji ladder](#carbon-emoji-ladder)
  - [Water emoji ladder](#water-emoji-ladder)
- [Install](#install)
- [CLI reference](#cli-reference)
- [Environment knobs](#environment-knobs)
- [Glossary](#glossary)
- [Methodology](#methodology)
  - [Per-query energy](#per-query-energy)
  - [Carbon and water from energy](#carbon-and-water-from-energy)
  - [Marginal fuel-mix carbon intensity](#marginal-fuel-mix-carbon-intensity)
  - [What we DON'T model](#what-we-dont-model)
  - [Embodied (Scope 3) carbon](#embodied-scope-3-carbon)
  - [Batching and uncertainty](#batching-and-uncertainty)
  - [Live CIF (grid carbon intensity)](#live-cif-grid-carbon-intensity)
  - [Region guessing](#region-guessing)
  - [Known limitations](#known-limitations)
- [Data refresh](#data-refresh)
- [Related work](#related-work)
  - [Carbonlog (CNaught)](#carbonlog-cnaught)
  - [claude-carbon (gwittebolle)](#claude-carbon-gwittebolle)
  - [EcoLogits (GenAI Impact / CodeCarbon)](#ecologits-genai-impact--codecarbon-non-profit)
  - [AI Energy Score (HF + Salesforce + Cohere + CMU)](#ai-energy-score-hugging-face--salesforce--cohere--cmu)
  - [Why does LLMonBar exist?](#why-does-llmonbar-exist)
  - [Roadmap items inspired by peers](#roadmap-items-inspired-by-peers)
- [Tests](#tests)
- [Roadmap](#roadmap)
- [References](#references)
  - [Methodology papers](#methodology-papers)
  - [Data sources](#data-sources)
  - [Industry, news, and context](#industry-news-and-context)
  - [Related tools and benchmarks](#related-tools-and-benchmarks)
  - [Runtime services](#runtime-services)

---

## Why

LLM inference has a measurable environmental cost — energy, grid carbon, cooling water — and at organizations with thousands of employees making thousands of LLM calls a day, that cost adds up. Most teams can measure **dollar** spend on LLMs but nothing else. This tool gives users a passive view of the non-dollar costs in a surface they already look at (the Claude Code statusline) without changing their workflow.

## What it does

- **Statusline.** After every turn, prints one line — raw number plus an emoji that signals scale at a glance: `🌍 6.71g 🚲 · 82mL 💧 · 3 turns`
- **Stop hook.** When a session ends, prints a 6-line summary block (with human analogies — "≈ 1.34 km by bike", "≈ 8 sips") and appends a structured record to `~/.cache/llmonbar/history.jsonl`.
- **`/eco` slash command.** A small dispatcher:
  - `/eco` (or `/eco report`) — per-day and per-model aggregate report across all sessions you've ever run with the hook installed.
  - `/eco on` / `/eco off` — toggle the statusline without editing `settings.json`. Persisted at `~/.cache/llmonbar/prefs.json`. Even when off, the Stop hook keeps recording sessions to history, so `/eco report` continues to work.
  - `/eco status` — show current statusline toggle, detected region, CIF + source, batch-size assumption, and history-file size.
  - `/eco reset` — clear `history.jsonl` (does not touch prefs).
  - `/eco compact` — trim history to last 5 records per session. Runs automatically on `/eco report`, so manual invocation is rare.

### Carbon emoji ladder

Each rung is a per-vehicle g CO₂/km figure. Statusline picks the largest mode whose g/km ≤ your session total — i.e. "your CO₂ ≈ N km in this mode."

| Emoji | Mode | g CO₂/km |
| --- | --- | --- |
| 🚲 | bike (lifecycle) | 5 |
| 🛴 | e-scooter (lifecycle) | 17 |
| 🛵 | moped (50cc ICE) | 75 |
| 🏍️ | motorcycle (mid-size ICE) | 150 |
| 🚙 | gas car (single occupant) | 200 |
| 🚛 | semi-truck (heavy-duty diesel) | 870 |
| 🚂 | diesel freight train (whole consist) | 3000 |

All rungs are **per-vehicle** so units stay consistent. Mass-transit modes (electric train, bus) are intentionally excluded — their natural unit is g CO₂/passenger-km, which isn't intuitive in this visual scale.

### Water emoji ladder

| Emoji | Range |
| --- | --- |
| 💧 | < 100 mL |
| 🥛 | < 5 L |
| 🚿 | < 100 L |
| 🛁 | < 1000 L |
| 🏊 | ≥ 1000 L |

## Install

1. Clone or copy this directory anywhere. Note its absolute path.

   ```sh
   git clone https://github.com/lovering810/llmonbar.git ~/Programming/llmonbar
   chmod +x ~/Programming/llmonbar/llmonbar.py
   ```

2. Merge `settings.snippet.json` into `~/.claude/settings.json`, replacing `ABSOLUTE_PATH` with the path to your `llmonbar.py`. If you already have a statusline or Stop hook configured, you'll need to manually reconcile — the script is happy to run alongside other hooks.

3. Copy `commands/eco.md` into `~/.claude/commands/eco.md` so `/eco` works:

   ```sh
   mkdir -p ~/.claude/commands
   cp commands/eco.md ~/.claude/commands/eco.md
   ```

   Edit the path in `eco.md` if your install lives somewhere other than `~/Programming/llmonbar`.

4. Restart Claude Code. You should see the eco statusline immediately.

### Combining with another statusline

If you already use a statusline plugin (e.g. [ccstatusline](https://www.npmjs.com/package/ccstatusline)), you can run both side by side using the included `statusline_combined.sh` wrapper. It pipes Claude Code's JSON to both commands and joins their output.

1. Use `settings.combined.snippet.json` instead of `settings.snippet.json` when merging into `~/.claude/settings.json`. Replace `ABSOLUTE_PATH` with the path to your llmonbar directory (not the `.py` file).

2. Set `LLMONBAR_OTHER_STATUSLINE` to the other statusline command. You can set it in your shell profile or in the `env` block of `settings.json`:

   ```jsonc
   // in ~/.claude/settings.json
   "env": {
     "LLMONBAR_OTHER_STATUSLINE": "npx -y ccstatusline@latest"
   },
   "statusLine": {
     "type": "command",
     "command": "bash ~/Programming/llmonbar/statusline_combined.sh"
   }
   ```

3. Restart Claude Code. Both statuslines appear on one line:

   ```
   ⎇ main | feat/xyz  🌍 6.71g 🚲 · 82mL 💧 · 3 turns
   ```

If `LLMONBAR_OTHER_STATUSLINE` is unset, the wrapper runs llmonbar alone.

## CLI reference

```
llmonbar statusline            # reads Claude Code JSON on stdin
llmonbar stop [--quiet]        # Stop-hook handler; appends to history
llmonbar report                # per-day and per-model breakdown
llmonbar region [--refresh]    # show / force-refresh serving-region guess
llmonbar cif [--refresh]       # show grid CIF + source for current region
```

## Environment knobs

All optional. Set in your shell, `~/.claude/settings.json` `env`, or inline on the command in `settings.snippet.json`.

| Variable | Default | Effect |
| --- | --- | --- |
| `LLMONBAR_EMOJI` | `1` | Set to `0` to drop emoji from statusline. |
| `LLMONBAR_ANALOGIES` | `1` | Set to `0` to drop "≈ X km by …" text from stop/report. |
| `LLMONBAR_BATCH_SIZE` | `32` | Assumed production batch size. See [Batching and uncertainty](#batching-and-uncertainty). |
| `LLMONBAR_LIVE_CIF` | `auto` | `auto` / `electricitymaps` / `watttime` / `off`. |
| `ELECTRICITYMAPS_API_KEY` | — | Enables live CIF via [ElectricityMaps](https://www.electricitymaps.com/). |
| `WATTTIME_USERNAME` / `WATTTIME_PASSWORD` | — | Enables live CIF via WattTime (US-only; v0.3+ — see below). |

## Glossary

The methodology section that follows uses several acronyms in close proximity. This is the lookup.

| Term | Expansion | What it means here |
| --- | --- | --- |
| **AR6** | Sixth Assessment Report (IPCC) | 2021–22 climate science synthesis; our `FUEL_CIF_G_PER_KWH` values come from its WG3 Annex II medians. |
| **CIF** | Carbon Intensity Factor | Grams of CO₂e emitted per kWh of electricity. Region-specific. We use *marginal* CIF (what new generation adds), not grid average. |
| **CO₂e** | Carbon dioxide equivalent | Standardized unit including methane, N₂O, etc. converted to CO₂'s warming potential. |
| **eGRID** | Emissions & Generation Resource Integrated Database | EPA's biennial dataset of US grid emissions by subregion. |
| **EIA** | Energy Information Administration | US agency; *Annual Energy Outlook* informs our forward-looking US fuel-mix shares. |
| **gas_cc / gas_sc** | Combined-cycle / simple-cycle natural gas | `cc` = efficient plant with steam heat recovery (~400 g CO₂/kWh). `sc` = peakers and Colossus-style turbines, no heat recovery (~600 g CO₂/kWh). |
| **GHG** | Greenhouse gas | Umbrella for CO₂, methane, N₂O, fluorinated gases. Reported as CO₂e. |
| **GPU** | Graphics Processing Unit | The hardware actually doing the inference. A100, H100, H200 are NVIDIA datacenter GPUs we map our model tiers to. |
| **ICE** | Internal Combustion Engine | Tailpipe-emitting vehicles in our carbon analogy ladder. |
| **IEA** | International Energy Agency | Multinational; their *Energy and AI* 2024 report informs our `AI_MARGINAL_FUEL_MIX`. |
| **IPCC** | Intergovernmental Panel on Climate Change | UN body that produces the AR6 reports we cite. |
| **LCA** | Life-Cycle Assessment | Methodology accounting for emissions across a product's full lifespan (manufacturing → use → disposal). Source of our embodied-carbon coefficient. |
| **LLM** | Large Language Model | The category of model we're measuring. |
| **MC** | Monte Carlo | Sampling-based uncertainty estimation. We run 10,000 draws per region to produce p10/p50/p90 bounds. |
| **NREL** | National Renewable Energy Laboratory | US DOE lab; source for `FUEL_WUE_SOURCE_L_PER_KWH` water values. |
| **PUE** | Power Usage Effectiveness | Datacenter overhead multiplier: total facility power ÷ IT power. AWS averages ~1.15. Lower is more efficient. |
| **REC** | Renewable Energy Certificate | Market instrument for accounting renewable electricity. We use *location-based* (physical grid) accounting, not REC-adjusted. |
| **Scope 1 / 2 / 3** | Direct / electricity / value-chain emissions | Greenhouse Gas Protocol categories. We model Scope 2 (operational electricity) + a slice of Scope 3 (GPU manufacturing). Scope 1 (direct combustion) and the rest of Scope 3 are out of scope. |
| **SDK** | Software Development Kit | Programmatic API client library (e.g. the `anthropic` Python package). Roadmap item: extract impact data from SDK logs. |
| **TPS** | Tokens Per Second | Output token throughput per query. Sourced from artificialanalysis.ai for the `MODEL_PERF` table. |
| **TTFT** | Time To First Token | Latency from request send to first streamed token; mostly captures input prefill cost. |
| **WUE** | Water Usage Effectiveness | Liters of water consumed per kWh of energy. Split into `WUE_site` (data-center cooling) and `WUE_source` (generation-side: cooling for thermal plants, evaporation for hydro reservoirs). |

## Methodology

### Per-query energy

Calibrated from [Yu et al., "How Hungry is AI?" (arXiv:2505.09598)](https://arxiv.org/html/2505.09598v1). The paper reports measured energy / water / carbon at 100-input, 300-output tokens for a set of named models on production GPU hardware. We bucket each known model into a tier (`nano` / `small` / `medium` / `large` / `reasoning` / `reasoning_xl`), normalize the paper's figure to a per-token *output* energy, then scale by your actual token counts.

**Input and output tokens have very different per-token energy costs.** Output tokens are decoded sequentially — one forward pass through the model per token. Input tokens are processed in parallel during prefill — thousands at once, in roughly the time one output token takes. We weight each **input** token at **10% of an output token's energy**, and **cache-read** tokens at **1%** (their prefill was already paid in an earlier turn). These ratios are informed by the arXiv paper's TPS/TTFT data and practitioner reports from vLLM, Anyscale, and Hugging Face; the Monte Carlo band on `energy_per_token` (0.5×–2.0×) absorbs the residual uncertainty in this coefficient.

Token counts are observed directly from the transcript — `input_tokens`, `output_tokens`, `cache_read_input_tokens`, and `cache_creation_input_tokens` are distinct fields reported per turn — so we can weight them differently.

The Stop summary and `/eco report` annotate each token type with the share of session energy it accounts for, so you can see the difference between a wordy model and a wordy user at a glance.

**Sanity-check formula** — from [Crewdle's carbon-accounting-LLM-inference post](https://crewdle.com/blog/carbon-accounting-llm-inference/): `gCO₂/USD = 1000 · τ · (j / 3.6×10⁶) · PUE · CI`. Used to cross-check the per-token figures during the data refresh; not in the runtime path.

### Carbon and water from energy

```
E_kWh             = energy_wh / 1000
CIF               = marginal_cif(region)                  (kg CO₂/kWh)
WUE_source        = marginal_wue_source(region)           (L/kWh)
CO₂_operational g = E_kWh × CIF × 1000
CO₂_embodied   g  = energy_wh × EMBODIED_CO2_G_PER_WH
CO₂_total      g  = operational + embodied
H₂O           mL  = ((E_kWh / PUE) × WUE_site + E_kWh × WUE_source) × 1000
```

The water formula comes directly from the arXiv paper: on-site cooling water depends on IT load (`E / PUE`), while electricity generation water is charged against the full grid draw.

### Marginal fuel-mix carbon intensity

For each region, we don't use the regional grid *average* CIF. We use a **marginal** CIF derived from the fuel mix that's powering new AI compute capacity in that region. Why marginal:

- **Average grid CIF includes legacy clean generation** (existing hydro, nuclear, established wind/solar) that's already fully subscribed. When a new AI workload lands, it doesn't get a share of that — it gets whatever's on the margin, which is usually whatever generator can ramp up next. In most US regions that's natural gas; in Europe it's increasingly renewables; in China it's still mostly coal.
- **It captures off-grid gas turbines naturally.** Sites like [xAI's Memphis Colossus](https://time.com/7308925/elon-musk-memphis-ai-data-center/) run on simple-cycle gas turbines (~600 g CO₂/kWh) rather than the grid. Anthropic's reported ~220K-GPU SpaceX compute deal likely places significant capacity in similar facilities. Whether this power comes from grid peakers or off-grid turbines doesn't change what's burning — both are `gas_sc` in our fuel mix.
- **It reflects the energy transition trajectory.** Regions where new builds are 80%+ renewables (Ireland, Germany, Pacific NW) show much lower marginal CIF than their grid averages suggest, because legacy fossil generation isn't growing. Regions where new builds are gas-heavy (Virginia, Tokyo) show *higher* marginal CIF.

The math:

```
marginal_cif(region) = Σ  share(fuel) × CIF(fuel)   for fuel in mix(region)
```

`FUEL_CIF_G_PER_KWH` uses IPCC AR6 WG3 Annex II median lifecycle values: coal 820, simple-cycle gas 600, combined-cycle gas 400, oil 650, nuclear 12, solar 40, wind 15, hydro 24, biomass 230 (all g CO₂e/kWh).

`AI_MARGINAL_FUEL_MIX` is calibrated from:
- IEA "[Energy and AI](https://www.iea.org/reports/energy-and-ai/energy-supply-for-ai)" 2024 report on AI-specific power supply trajectories.
- EIA Annual Energy Outlook 2024 for US regional detail.
- Ember 2024 for European mixes.

Currently shipped mixes (in % shares; gas_cc = combined-cycle, gas_sc = simple-cycle turbines):

| Region | dominant | gas_cc | gas_sc | coal | nuclear | solar | wind | hydro | resulting CIF |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| us-east-1 (Virginia) | gas_cc | 40 | 25 | 5 | 8 | 12 | 8 | 2 | **358** |
| us-east-2 (Ohio) | gas_cc | 45 | 15 | 15 | 5 | 10 | 8 | 2 | **399** |
| us-west-2 (Oregon) | hydro | 15 | 5 | – | – | 15 | 30 | 35 | **109** |
| eu-west-1 (Ireland) | wind | 20 | 5 | – | – | 15 | 55 | 5 | **125** |
| eu-central-1 (Germany) | solar | 25 | 5 | 8 | – | 32 | 25 | 5 | **213** |
| ap-northeast-1 (Tokyo) | gas_cc | 35 | 10 | 10 | 20 | 18 | 4 | 3 | **293** |

The stop summary surfaces both the CIF and the dominant marginal fuel: `(region=us-east-1, CIF=358 g/kWh via marginal, mostly gas_cc, batch=32, ±30%)`.

#### Live CIF as an override

`ELECTRICITYMAPS_API_KEY` still works — when set, the script fetches the zone's current carbon intensity from [ElectricityMaps](https://www.electricitymaps.com/) and uses that instead of the static marginal value.

**Note:** ElectricityMaps reports *current* grid CIF, which is closer to average than marginal. It has better temporal granularity (hourly) but doesn't have the "what's being added for new load" framing. Use it when you want diurnal variation; use static marginal when you want the principled answer.

#### Source-side water also comes from the fuel mix

Different fuels need different amounts of water at the generation step: nuclear and coal need a lot (cooling towers), gas needs much less, wind and solar essentially none, hydro reservoirs lose substantial water to evaporation. So `WUE_source` is also computed from the per-region fuel mix using `FUEL_WUE_SOURCE_L_PER_KWH`.

This produces some intuitive-but-surprising patterns: us-west-2 (Oregon) has *lower* CIF but *higher* water than us-east-1 (Virginia), because a hydro-dominant mix is carbon-clean but water-intensive at the reservoir — see the next section for the substantial caveats on that hydro number.

#### The contested hydro water number

Hydroelectric water consumption is one of the most disputed numbers in LCA. Published values range from ~0.04 L/kWh to >200 L/kWh — **five orders of magnitude** — and which one you cite depends on a methodological choice nobody fully agrees on. We use **17 L/kWh** in `FUEL_WUE_SOURCE_L_PER_KWH` because it's the NREL/Macknick 2012 median and the most-cited mid-range value, but you should know that's a judgment call, not a settled fact.

**What gets measured.** A reservoir behind a dam has a large water surface exposed to air, so it evaporates water that wouldn't have evaporated if the river were free-flowing. Hot/dry-climate reservoirs (Lake Powell, Lake Mead) evaporate vastly more per kWh than cool/wet-climate ones (Norwegian fjords, BC dams). **Run-of-river hydro has essentially zero water consumption** because there's no reservoir. So even before allocation, geographic variation alone is ~100×.

**The allocation problem (this is the real fight).** Most reservoirs serve multiple purposes: flood control, irrigation, drinking water, recreation, fish habitat, *and* power generation. The reservoir — and its evaporation — exists whether or not turbines spin. So how much of that evaporation should be charged to electricity? Four common methods give wildly different answers:

| Method | Logic | Typical L/kWh |
| --- | --- | --- |
| **Total** | Charge all reservoir evaporation to hydropower | 50–200+ |
| **Marginal** | Only the extra evaporation caused by raising the reservoir | 5–30 |
| **Economic** | Pro-rata by revenue/value across uses | 2–20 |
| **Energy/flow** | Pro-rata by water actually released through turbines | 0.04–5 |

The three most-cited peer-reviewed papers each pick a method and arrive at very different answers:

- **Mekonnen & Hoekstra 2012** ("The blue water footprint of electricity from hydropower") used **total allocation** and reported a global average of ~79 L/kWh with extreme variance. Frequently cited as authoritative; many headlines about "AI water use" trace back to numbers in this family.
- **NREL / Macknick 2012** used a tighter methodology and reported a median of **~17 L/kWh** for reservoir hydro. **This is what we ship.**
- **Bakken et al. 2017** argued the Mekonnen numbers double-count and proposed marginal/economic allocation, getting figures in the **1–5 L/kWh** range.

All three are peer-reviewed; they're answering slightly different questions about how to attribute a shared resource.

**Why this matters for LLMonBar.** Our 17 L/kWh hydro figure visibly changes the regional comparison: us-west-2 (35% hydro) shows *higher* water than us-east-1 (2% hydro), even though it's much cleaner on CO₂. That's a defensible read of the methodology — but if we used Bakken-aligned numbers (say 3 L/kWh), us-west-2's water for a medium session drops from ~38 mL to ~10 mL, and Oregon looks unambiguously better than Virginia on both axes. **The CO₂ comparison doesn't change at all.**

**My read.** Total allocation feels like double-counting — those reservoirs were largely built for irrigation and flood control decades before hydropower was the dominant economic justification, and they'd still evaporate without turbines. Energy/flow allocation under-counts because reservoir surface area *is* the cost of having dispatchable hydropower (vs. run-of-river). The truth is somewhere in the middle. NREL's 17 L/kWh sits in that middle. We picked it for that reason, not because it's the "right" answer.

**Known limits of our model:**

- **Pumped-storage hydro** is grouped with reservoir hydro in `FUEL_WUE_SOURCE_L_PER_KWH`, but pumped storage has tiny reservoirs relative to its energy output and should be much lower. As pumped storage's share of "hydro" grows for grid stabilization, this lump gets less accurate.
- **Climate variation** within a region is not modeled. A hydro-heavy region in a hot/dry zone (e.g. parts of the US Southwest) has meaningfully higher per-kWh water than a hydro-heavy region in a cool/wet zone (Norway, BC). We use a single global hydro number.
- **The 17 number could be wrong by ~3×** in either direction even before climate variation. If your headline number depends on the hydro figure being precise, treat the answer as a coin-flip.

If you want to adjust this: `FUEL_WUE_SOURCE_L_PER_KWH["hydro"]` is a single number in `llmonbar.py`. Change it, recompute, done.

### What we DON'T model

- **NOx, VOCs, formaldehyde, methane leakage.** Gas turbines (both grid peakers and off-grid sites like Colossus) emit co-pollutants with real local health impacts. Quantifying a "g of NOx" alongside a "g of CO₂" is methodologically ugly without a damage function tied to population proximity and atmospheric chemistry, so we leave it out. The `gas_sc` share in a region's mix should be read as a flag that this gap exists: high gas_sc shares (e.g. us-east-1 at 25%) mean pollutants are also present in those numbers but uncounted.
- **Time-of-day grid variation.** Static marginal mix is annual. Live CIF (when enabled) gives hourly grid average but isn't marginal.
- **Per-call data center routing.** We assume every query goes to the geolocated region. Anthropic may route differently; we have no way to observe this.
- **Failed API calls / locally-generated transcript messages.** Claude Code injects messages tagged `model="<synthetic>"` when something fails on the client side — API 5xx errors, capacity-related retries that never reached a real model, network failures. These have all-zero `usage` because no inference happened, so they contribute zero to all our numbers anyway. We filter them out of `parse_transcript` so they don't clutter the by-model breakdown in reports. The (small) real cost of failed-call infrastructure on Anthropic's side, and of client-side retry CPU, isn't attributable from the transcript and isn't counted.

### Embodied (Scope 3) carbon

In addition to *operational* carbon from electricity, every inference GPU carries a manufacturing footprint that should be amortized over its lifetime. We borrow the per-GPU LCA numbers from [ozcanmiraay/vidur-energy](https://github.com/ozcanmiraay/vidur-energy)'s `gpu_configs.py` — A100 ≈ 150 kg CO₂e, H100 ≈ 180 kg, A40 ≈ 100 kg — and amortize over a defensible inference-GPU lifecycle: 4 years × 8760 h × ~70% duty cycle ≈ 24,500 effective use-hours.

Both embodied and operational scale with per-query GPU-time, and our per-query Wh figure is already an attribution-share of GPU-time (see [Batching and uncertainty](#batching-and-uncertainty) below). So we express embodied as a single coefficient `EMBODIED_CO2_G_PER_WH = 0.0175` and add it to operational. In the eGRID 2022 us-east-1 case, embodied adds ~5% on top of operational — small but systematic, and a real component of LLM inference impact that we previously omitted.

The stop summary and `/eco` report break out the operational/embodied split. The statusline shows the total only. Records written by v0.2 lack the split — they're treated as 100% operational in aggregates, so historical totals aren't silently inflated.

> **A note on the vidur-energy data:** we borrow only the per-GPU manufacturing numbers from that repo. Their `calculator.py` multiplies `manufacturing_emissions × gpu_hours` directly, which is dimensionally broken (it scales lifetime emissions by hours of use, not amortizing over lifetime hours). The correct approach is per-Wh amortization, as above.

### Batching and uncertainty

The single biggest source of uncertainty in our numbers is the **batch size** the underlying provider runs in production — i.e., how many queries the GPU is serving simultaneously when yours is decoded.

There are two batch-size constants in the code, on purpose:

- **`BATCH_SIZE_CALIBRATION = 8`** — what [arXiv:2505.09598](https://arxiv.org/html/2505.09598v1) actually measured per-query Wh at. This is baked numerically into `TIER_OUTPUT_WH` and can't change without re-deriving the table.
- **`BATCH_SIZE_DEFAULT = 32`** — our best estimate of standard production batching, used to rescale the paper's raw numbers.

The economic argument for higher production batching is summarized in Mlechner's ["The Economics of LLM Inference: Batch Sizes"](https://mlechner.substack.com/p/the-economics-of-llm-inference-batch): production endpoints serve "dozens or hundreds of requests sharing the GPU" because batching is what makes inference profitable per dollar. Provider tier structure confirms it — Anthropic's Opus 4.6 "fast tier" is sold at 2.5× the speed for 3× the price, which is exactly the econometric signature of trading batch depth (and thus latency) for throughput. We pick **32** as a low-end-of-"dozens" default: matches common vLLM/TGI `max_num_seqs` production caps and is conservative enough to avoid under-counting impact.

Per-query numbers are rescaled by `BATCH_SIZE_CALIBRATION / batch_size`. With the default 32, that's 8/32 = 0.25 — so out of the box, every per-query figure (energy, both CO₂ components, water) is 1/4 the paper-raw value. Set `LLMONBAR_BATCH_SIZE=8` to recover the paper-raw numbers:

```sh
LLMONBAR_BATCH_SIZE=8   claude   # paper's measured numbers, no rescale
LLMONBAR_BATCH_SIZE=128 claude   # aggressive production estimate
```

Key claim: both per-query operational and per-query embodied scale by the same factor when batch size changes. So:

- **Absolute** per-query numbers are sensitive to the batching assumption and may be off by 2–4× either way.
- The **ratio** of embodied to operational (~5% at us-east-1) is robust to batching, because the scaling cancels.

The stop summary header reflects the assumption in use: `(region=us-east-1, CIF source=static, batch=32, ±30%)`.

### Live CIF (grid carbon intensity)

Static `REGION_DEFAULTS` give a defensible baseline, but grid carbon varies hour-to-hour with renewables curtailment, demand, and time of day. Two live providers are supported:

- **ElectricityMaps** (preferred default) — broad global coverage, free tier sufficient for one call per hour. Set `ELECTRICITYMAPS_API_KEY=...`. The script maps each AWS region to an EM zone (`EM_ZONE` in the source). Results are cached at `~/.cache/llmonbar/cif-<region>.json` for 1 hour.
- **WattTime** — US-only, marginal emissions. Stubbed in v0.2; will resolve in v0.3 once the API tier question is sorted. The free tier returns only a relative signal index, not absolute kg/kWh, so it needs paid AER access for direct compatibility with our formula.

Without credentials, `LLMONBAR_LIVE_CIF=auto` falls back to the static table. Use `LLMONBAR_LIVE_CIF=off` to force static even when a key is set. `llmonbar cif` reports the current CIF and which source produced it.

### Region guessing

We can't directly observe which region Anthropic serves you from (`api.anthropic.com` resolves to Anthropic-owned IPs, not AWS edge). Instead, on first run LLMonBar geolocates your **local public IP** via `ipapi.co` and assumes Anthropic routes you to a nearby region — e.g. a request from California gets mapped to `us-west-2`, one from Frankfurt to `eu-central-1`. The mapping is in `GEO_TO_REGION` in `llmonbar.py` (country code, with US state-level breakdowns).

The result is cached in `~/.cache/llmonbar/region.json` for a week and tagged with `"source": "geolocated"` or `"source": "fallback"` so the `region` subcommand reports which one happened:

```
$ llmonbar region
us-east-1  (geolocated; {'country': 'US', 'state': 'NC', 'city': 'Raleigh'})
```

Force a re-lookup with `llmonbar region --refresh`. `REGION_DEFAULTS` ships values for `us-east-1`, `us-east-2`, `us-west-2`, `eu-west-1`, `eu-central-1`, and `ap-northeast-1`. Geolocations outside that set fall back to `us-east-1`.

If you're on a corporate VPN that egresses through a remote datacenter, the geolocation will reflect that exit point, not your physical location. CloudFlare WARP and similar transit-only services typically don't change egress geography, so they don't affect this lookup.

### Known limitations

- **Estimates, not measurements.** Anthropic does not expose per-call GPU type, batch size, datacenter PUE, or (live) grid carbon intensity. Numbers are accurate to within ~30%.
- **Tier fallback.** Models not in `MODEL_TIER` are classified by name heuristics. When a new family launches, this needs a manual update — see the `DATA REFRESH` block in `llmonbar.py`.
- **Token weighting.** Input and cache-read tokens use rough multipliers (10% and 1% of an output token's cost). Real prefill cost varies with context length and hardware.
- **AWS-only region assumption.** Anthropic serves on AWS as of v0.2. If that changes (Azure, GCP, on-prem), `REGION_DEFAULTS` and `EM_ZONE` need updating.

## Data refresh

Data tables in `llmonbar.py` go stale on different cadences:

| Table | Refresh cadence | Source |
| --- | --- | --- |
| `TIER_OUTPUT_WH` | Quarterly | arXiv:2505.09598 + successors |
| `REGION_DEFAULTS` (PUE, WUE_site) | Annually | AWS sustainability report |
| `FUEL_CIF_G_PER_KWH` | Every few years | IPCC AR6 WG3 medians |
| `FUEL_WUE_SOURCE_L_PER_KWH` | Every few years | NREL, arXiv:2505.09598 |
| `AI_MARGINAL_FUEL_MIX` | Annually | IEA Energy and AI, EIA AEO, Ember |
| `EMBODIED_CO2_G_PER_WH` | Annually | GPU LCA studies, vidur-energy |
| `CARBON_MODES` | Annually | EPA / EEA / ICCT / SmartWay |
| `BATCH_SIZE_DEFAULT` | Ad hoc | Industry batching reports |

Procedure for each is documented in the `DATA REFRESH` comment block at the top of `llmonbar.py`. Bump `LAST_REFRESH` and `NEXT_DUE` when you update.

| Field           | Value         |
| --------------- | ------------- |
| `LAST_REFRESH`  | `2026-05-20`  |
| `NEXT_DUE`      | `2026-08-20`  |
| Source          | arXiv:2505.09598v1 (May 2025) |

## Related work

We are not the only ones doing this. As of mid-2026 several adjacent tools exist; this section describes each and how LLMonBar compares. If your needs differ from ours, you may be better served by one of these.

### [Carbonlog](https://www.cnaught.com/blog/how-to-actually-measure-the-carbon-footprint-of-ai-code) (CNaught)

The closest direct peer. Claude Code plugin, adds a statusline, parses transcripts via hooks. Uses the **Jegham et al. 2025** "first principles" framework: `inference_time = TTFT + output_tokens / TPS` per model, with TTFT and TPS sourced from [Artificial Analysis](https://artificialanalysis.ai) benchmarks, multiplied by system power draw and PUE. Statistically infers GPU hardware per model. Reports uncertainty via Monte Carlo (10,000 draws). SQLite storage with optional anonymous metric sync.

LLMonBar matches Carbonlog on the methodological axes worth matching:

- **Per-model TTFT/TPS calibration** — `MODEL_PERF` table sourced from Artificial Analysis; `energy_wh` dispatches to a perf-based formula for known models, falling back to tier-based for novel ones.
- **Per-model GPU mapping for embodied carbon** — `TIER_GPU` plus `GPU_EMBODIED_G_PER_WH` so smaller-tier models (A100) and larger-tier models (H100) get appropriate embodied coefficients.
- **Monte Carlo uncertainty bounds** — `mc_session` runs 10,000 draws once per Stop hook / `/eco report` invocation (per-invocation, not per-call — see [Batching and uncertainty](#batching-and-uncertainty) for why) and surfaces p10/p50/p90 for every metric.

LLMonBar adds, beyond Carbonlog:

- **Marginal fuel-mix CIF per region.** Carbonlog uses a fixed AWS global average of 0.287 kgCO₂e/kWh; we compute per-region marginal CIF ranging from 109 g/kWh (us-west-2 hydro) to 399 g/kWh (us-east-2 Ohio gas + coal). Captures the off-grid gas turbine reality (Colossus / Anthropic-SpaceX deal) as a `gas_sc` fuel-mix share.
- **Embodied / Scope 3 carbon.** Carbonlog explicitly excludes it "consistent with Jegham methodology"; we include it (~5% of total at us-east-1, derived from vidur-energy's per-GPU LCA numbers).
- **Water.** Carbonlog doesn't address it; we do, with the hydro-allocation methodology dispute documented at length.
- **Cache reads counted.** Carbonlog skips them; we count at 1% of regular input cost.
- **`/eco on`/`off` runtime toggle** without re-editing `settings.json`.
- **Per-region marginal fuel mix in display** so users can see which fuel is driving their CIF.

Two genuine differences (not gaps either way):

- **Storage format.** Carbonlog uses SQLite; we use JSONL. SQLite is more queryable; JSONL is easier to inspect and tail.
- **Anonymous metric sync.** Carbonlog has it as an opt-in for org-level aggregation; we don't. This is a roadmap item, not a methodological gap.

Carbonlog also makes a **triangulation point** worth knowing: they critique EcoLogits' assumed batch size of 64, arguing empirical data suggests **4–16 is more realistic** for production. Our default of 32 sits between these anchor points; `LLMONBAR_BATCH_SIZE` lets you override.

### [claude-carbon](https://github.com/gwittebolle/claude-carbon) (gwittebolle)

Claude Code-specific, MIT-licensed, with a richer statusline that combines cost + context window % + 5-hour burn-rate prediction: `Opus 4.7 ▓▓▓░░░░░░░ 35% | $0.50 · 65g CO₂ | Use 24% ↻13:00`. A 🔥 prefix fires when sustained usage would overshoot the Anthropic 5-hour limit.

**Where claude-carbon is better:** the integrated cost + usage + burn-rate statusline is a nicer ambient UX for power users who want to see budget alongside carbon.

**Where LLMonBar is better:** they use a fixed AWS grid average (0.287 kg/kWh, same as Carbonlog), no marginal mix, no embodied, no water, no Monte Carlo bounds, no per-model TTFT/TPS calibration, no tier-classification source signaling. They explicitly exclude cache reads (we count them at 1%).

### [EcoLogits](https://ecologits.ai/latest/) (GenAI Impact / CodeCarbon non-profit)

The established general-purpose Python SDK for per-call LLM environmental impact tracking. Published in JOSS 2025. Wraps OpenAI, Anthropic, Mistral, Hugging Face clients and returns per-call energy and GHG with a usage / embodied split. Has a no-code companion calculator on Hugging Face.

**Where EcoLogits is better:** broader provider coverage (works with any major API client, not just Claude Code); academic publication backing; mature community.

**Where LLMonBar is better:** zero workflow change (you don't have to wrap your Anthropic client); marginal fuel-mix CIF per region (they use per-region grid averages); water included with the hydro caveat; per-region marginal mix instead of a single batching/region pair; runtime toggleable. EcoLogits has water on its roadmap but not shipped yet.

### [AI Energy Score](https://huggingface.co/spaces/AIEnergyScore/Leaderboard) (Hugging Face + Salesforce + Cohere + CMU)

Not a tracker — a benchmark. Standardized energy efficiency ratings (1–5 stars) for 166 models across 10 tasks, all benchmarked on NVIDIA H100 GPUs with [CodeCarbon](https://codecarbon.io/) measuring draw. [v2](https://huggingface.co/blog/sasha/ai-energy-score-v2) (late 2025) added reasoning-model coverage and found reasoning models use **30× more energy on average** than their non-reasoning equivalents (up to 700× for the same base model with reasoning enabled, due to 300–800× more tokens generated). The EU AI Act Code of Practice now explicitly calls for inference energy benchmarks of this kind.

**Use case:** model comparison and selection — "which model should I use if I care about energy?" — rather than per-session tracking. The two purposes are complementary; surfacing the star rating for the active model in `/eco status` would be a natural future addition.

### Why does LLMonBar exist?

LLMonBar is what you get when you take Carbonlog's careful methodology (per-model performance, Monte Carlo bounds, GPU specificity) and combine it with EcoLogits' broader impact framing (embodied carbon, eventually water) and then add the regional / fuel-mix sensitivity that none of the existing tools have. The result is a Claude Code plugin that:

- ships per-region marginal CIF reflecting which fuels actually power new AI compute (gas-heavy in US East, hydro-clean in Pacific NW, renewables-led in Europe);
- accounts for off-grid gas turbines (Colossus-style) as a fuel-mix share rather than a separate topology;
- includes both embodied carbon and water with their methodological disputes documented in-line;
- reports Monte Carlo uncertainty ranges (10,000 draws, per-invocation) alongside point estimates;
- ships a toggleable statusline plus a `/eco` dispatcher for control, with `/eco status` to inspect the current configuration.

If you want a richer **budget + carbon statusline**, claude-carbon. If you want **broad provider coverage** across non-Anthropic APIs, EcoLogits. If you want **model selection guidance**, AI Energy Score. If your needs match the above list, this tool.

### Roadmap items inspired by peers

- **AI Energy Score star rating in `/eco status`.** Surface the benchmark grade alongside our regional CIF info.
- **Anonymous opt-in metric sync** (Carbonlog has it). Useful for org-level rollouts where you want aggregate trends without naming individuals.
- **Opt-in Artificial Analysis API fetch** for unknown models — triggered only on cache miss, with `ARTIFICIAL_ANALYSIS_API_KEY` set. Would reduce reliance on the fallback heuristic for novel models.

## Tests

A stdlib `unittest` suite lives at `test_claude_eco.py`. Run it with:

```sh
python3 -m unittest test_claude_eco.py -v
```

The suite covers data-table invariants (every fuel in a region's mix must exist in both the CIF and WUE tables; mix shares must sum to 1.0), numerical correctness (marginal_cif and marginal_wue_source per region; energy_wh reproduces the arXiv paper's 0.836 Wh for Claude-3.7 Sonnet at B=8), batch-size scaling invariants (including the load-bearing "embodied ratio is robust to batch size" claim), tier classification, transcript parsing under noise, and formatter edge cases. ~50 tests, runs in milliseconds, no dependencies.

When you refresh a data table and a pinned numeric assertion fails, that's a *feature* — the test forces you to acknowledge the change consciously rather than letting numbers drift silently.

## Roadmap

- v0.1 — Claude Code statusline + Stop hook + `/eco` report.
- v0.2 — Emoji ladder for at-a-glance scale, human analogies (transport km / sips / showers), live CIF via ElectricityMaps, env-var knobs.
- v0.3 — Embodied (Scope 3) carbon from GPU LCA; refreshed CIF; explicit batch-size knob.
- **v0.4 (current)** — Marginal fuel-mix CIF and WUE per region (IPCC AR6 plus IEA Energy and AI 2024), replacing single-value grid averages. Captures off-grid gas turbines (Colossus / Anthropic-SpaceX deal) as a fuel-mix share, not a separate topology.
- v0.5 — WattTime live CIF (US marginal emissions); Cursor / VS Code Copilot Chat integration.
- v0.6 — Browser-extension shim for chat.anthropic.com and chatgpt.com.
- v0.7 — Org-level aggregation: opt-in upload of `history.jsonl` summaries.

## References

Consolidated list of everything cited in the methodology, data tables, and Related Work sections. Most of these are also linked inline where they're first relevant.

### Methodology papers

- Yu et al. (May 2025). *How Hungry is AI? Estimating the Operational Carbon and Water Footprint of LLM Inference*. [arXiv:2505.09598](https://arxiv.org/abs/2505.09598). Anchor for our per-tier energy table and the water formula.
- Jegham et al. (2025). Framework cited by [Carbonlog](https://www.cnaught.com/blog/how-to-actually-measure-the-carbon-footprint-of-ai-code); first-principles `inference_time × power × PUE` decomposition. We use a token-energy parameterization instead, but inherit the GPU-power framing.
- Crewdle (2024). *[Carbon Accounting for LLM Inference](https://crewdle.com/blog/carbon-accounting-llm-inference/)*. `gCO₂/USD = 1000 · τ · (j / 3.6×10⁶) · PUE · CI`. Sanity-check formula during data refresh.
- Vidur-Energy team (July 2025). *Quantifying the Energy Consumption and Carbon Emissions of LLM Inference via Simulations*. [arXiv:2507.11417](https://arxiv.org/abs/2507.11417). Companion paper to the [ozcanmiraay/vidur-energy](https://github.com/ozcanmiraay/vidur-energy) repo we borrow per-GPU LCA numbers from.

### Data sources

- IPCC. *[Sixth Assessment Report (AR6), Working Group III](https://www.ipcc.ch/report/ar6/wg3/)*. Annex II median lifecycle values for `FUEL_CIF_G_PER_KWH`.
- IEA. *[Energy and AI](https://www.iea.org/reports/energy-and-ai)* (2024). Regional marginal fuel-mix projections for `AI_MARGINAL_FUEL_MIX`.
- EPA. *[eGRID](https://www.epa.gov/egrid)*. US subregion grid-emissions dataset.
- EIA. *[Annual Energy Outlook](https://www.eia.gov/outlooks/aeo/)* (2024). Forward-looking US fuel-mix shares.
- Ember. *[European Electricity Review](https://ember-energy.org/)* (2024). European marginal mix calibration.
- AWS. *[Sustainability report](https://sustainability.aboutamazon.com/products-services/aws-cloud)*. PUE and WUE_site per region.
- Mekonnen & Hoekstra (2012). *The blue water footprint of electricity from hydropower*. [Hydrology and Earth System Sciences 16: 179–187](https://hess.copernicus.org/articles/16/179/2012/). Total-allocation hydro water (~79 L/kWh).
- Macknick et al. / NREL (2012). *Operational water consumption and withdrawal factors for electricity generating technologies*. [NREL/TP-6A20-50900](https://www.nrel.gov/docs/fy11osti/50900.pdf). Mid-range hydro water (~17 L/kWh, what we use); source for `FUEL_WUE_SOURCE_L_PER_KWH`.
- Bakken et al. (2017). *Water consumption from hydropower plants — review of published estimates and an assessment of the concept*. [HESS 21: 3919–3942](https://hess.copernicus.org/articles/21/3919/2017/). Argues for marginal allocation (~1–5 L/kWh).
- Bloom Energy (November 2025). *Data Center Power Report*. Off-grid data center projections (1/3 of US data centers by 2030).

### Industry, news, and context

- Wired (2025). *[Elon Musk SpaceX gas turbines & Grok](https://www.wired.com/story/elon-musk-spacex-spending-gas-turbines-grok/)*. xAI Memphis Colossus gas-turbine fleet.
- TIME (2025). *[Memphis Colossus and the human cost of AI](https://time.com/7308925/elon-musk-memphis-ai-data-center/)*. Pollution / health impacts of simple-cycle turbines near residential areas.
- MindStudio (2025). *[Anthropic-SpaceX compute deal explainer](https://www.mindstudio.ai/blog/anthropic-spacex-deal-claude-rate-limits-explained)*. ~220K GPU lease, rate-limit context.
- sustainabilityonline.net (2025). *[A third of US data centres could be off-grid by 2030](https://sustainabilityonline.net/news/a-third-of-us-data-centres-could-be-off-grid-by-2030-study-suggests/)*. Summary of the Bloom Energy report above.
- Mlechner Substack (2025). *[The Economics of LLM Inference: Batch Sizes](https://mlechner.substack.com/p/the-economics-of-llm-inference-batch)*. Provider economics for `BATCH_SIZE_DEFAULT = 32`.

### Related tools and benchmarks

- [Carbonlog](https://www.cnaught.com/blog/how-to-actually-measure-the-carbon-footprint-of-ai-code) (CNaught). Closest peer; Jegham-framework Claude Code plugin with Monte Carlo bounds.
- [claude-carbon](https://github.com/gwittebolle/claude-carbon) (gwittebolle). Claude Code statusline combining cost + burn-rate + carbon.
- [EcoLogits](https://ecologits.ai/latest/) (GenAI Impact / CodeCarbon non-profit). General-purpose Python SDK wrapper, JOSS 2025.
- [AI Energy Score](https://huggingface.co/spaces/AIEnergyScore/Leaderboard) (Hugging Face + Salesforce + Cohere + CMU). Standardized 1–5 star benchmark across 166 models. [v2 blog post](https://huggingface.co/blog/sasha/ai-energy-score-v2).
- [CodeCarbon](https://codecarbon.io/). Underlying measurement library used by AI Energy Score.
- [Artificial Analysis](https://artificialanalysis.ai/). Source of per-model TTFT/TPS in `MODEL_PERF`. [API reference](https://artificialanalysis.ai/api-reference) for future automated refresh.
- [ozcanmiraay/vidur-energy](https://github.com/ozcanmiraay/vidur-energy). Extension of Microsoft's Vidur simulator with energy tracking; source of our embodied per-GPU figures.
- [Awesome Green AI](https://github.com/samuelrince/awesome-green-ai). Curated list of related tools and resources.

### Runtime services

- [ElectricityMaps](https://www.electricitymaps.com/). Optional live grid CIF (requires `ELECTRICITYMAPS_API_KEY`).
- [WattTime](https://www.watttime.org/). Optional live US marginal CIF (planned for v0.5).
- [ipapi.co](https://ipapi.co/). Public-IP geolocation for region guessing (one call per week, cached).
- [AWS IP ranges](https://ip-ranges.amazonaws.com/ip-ranges.json). Scaffolding kept for future use; not currently dispatched against.
