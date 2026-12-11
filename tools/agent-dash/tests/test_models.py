import os

os.environ["AGENT_DASH_IGNORE_LOCAL"] = "1"
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

STATIC = Path(__file__).resolve().parents[1] / "static"

from dash.models import HARNESS_NAMES, full_name, harness_of, model_key, model_name, run_model_key
from dash.pricing import cost
from dash.projectfeed import _tool_key as _feed_tool_key
from dash.store import _drop_launch_echoes
from dash.store.util import TOOL_KEYS, _tool_key


class ModelKeyTest(unittest.TestCase):
    def test_families_and_models(self):
        cases = {
            "composer-2.5": ("cursor", "composer-2.5"),
            "grok-4.7[context=500k,reasoning_effort=xhigh,fast=false]": ("cursor", "grok-4.7"),
            "grok-4.7-high": ("cursor", "grok-4.7"),
            "glm-5.3": ("glm", "glm-5.3"),
            "glm-5.3-flash": ("glm", "glm-5.3-flash"),
            "muse-spark-1.3-contributor": ("muse", "muse-spark-1.3"),
            "muse-wonder-full-1.0": ("muse", "muse-wonder-1.0"),
            "claude-opus-5-5": ("claude", "opus"),
            "claude-haiku-5-5": ("claude", "haiku"),
            "<synthetic>": ("other", "other"),
            "dagster:catalog_load_job": ("dagster", "dagster:catalog_load_job"),
        }
        for model, want in cases.items():
            self.assertEqual(model_key(model), want, model)

    def test_unrecorded_model_uses_the_tier(self):
        self.assertEqual(
            model_key("identity_tcgjp_refresh_job", "LIGHT dagster"),
            ("dagster", "dagster:identity_tcgjp_refresh_job"),
        )
        self.assertEqual(run_model_key({"model": None, "tier": "grok", "source": "grok"}), "cursor-unknown")
        self.assertEqual(run_model_key({"model": "", "tier": "muse"}), "muse-unknown")
        self.assertEqual(run_model_key({"model": None, "tier": "haiku"}), "haiku")


class MusePlaceholderTest(unittest.TestCase):
    """The muse CLI records the bare id ``muse``; it bills as the contributor model."""

    def test_bare_muse_id_maps_to_the_contributor_key(self):
        self.assertEqual(model_key("muse"), ("muse", "muse-spark-1.3-contributor"))
        self.assertEqual(
            run_model_key({"model": "muse", "tier": "muse", "source": "muse"}),
            "muse-spark-1.3-contributor",
        )

    def test_bare_muse_id_displays_as_spark(self):
        self.assertEqual(model_name("muse"), "muse Spark 1.3")

    def test_bare_muse_id_prices_at_the_contributor_rate(self):
        self.assertAlmostEqual(cost("muse", 1_000_000, 1_000_000, 0, 0), 0.3)

    def test_bare_muse_run_counts_in_the_muse_lane(self):
        run = {"model": "muse", "tier": "muse", "source": "muse"}
        self.assertEqual(_tool_key(run), "muse")
        self.assertEqual(_feed_tool_key(run), "muse")


class MuseEmberTest(unittest.TestCase):
    """Muse Ember is a free catalog model; it must not read as muse-unknown."""

    def test_ember_id_maps_to_its_own_key(self):
        self.assertEqual(model_key("muse-ember-1.0"), ("muse", "muse-ember-1.0"))
        self.assertEqual(
            run_model_key({"model": "muse-ember-1.0", "tier": "muse", "source": "muse"}),
            "muse-ember-1.0",
        )

    def test_ember_id_displays_as_ember(self):
        self.assertEqual(model_name("muse-ember-1.0"), "muse Ember 1.0")

    def test_ember_id_prices_at_zero(self):
        self.assertEqual(cost("muse-ember-1.0", 1_000_000, 1_000_000, 0, 0), 0)

    def test_ember_run_counts_in_the_muse_lane(self):
        run = {"model": "muse-ember-1.0", "tier": "muse", "source": "muse"}
        self.assertEqual(_tool_key(run), "muse")
        self.assertEqual(_feed_tool_key(run), "muse")

    def test_ember_11_ids_map_to_the_contributor_key(self):
        for model in ("muse-ember-1.1-contributor", "muse-ember-1.1"):
            self.assertEqual(model_key(model), ("muse", "muse-ember-1.1-contributor"), model)
            self.assertEqual(
                run_model_key({"model": model, "tier": "muse", "source": "muse"}),
                "muse-ember-1.1-contributor",
                model,
            )

    def test_ember_11_id_displays_as_ember_11(self):
        self.assertEqual(model_name("muse-ember-1.1-contributor"), "muse Ember 1.1")
        self.assertEqual(model_name("muse-ember-1.1"), "muse Ember 1.1")

    def test_ember_11_ids_price_at_zero(self):
        for model in ("muse-ember-1.1-contributor", "muse-ember-1.1"):
            self.assertEqual(cost(model, 1_000_000, 1_000_000, 0, 0), 0, model)


class BeamFamilyTest(unittest.TestCase):
    def test_beam_ids_map_to_beam(self):
        cases = {
            ("reflection/beam:free", "pi pi"): ("beam", "beam"),
            ("reflection/Beam-1.0-501B-A23B", "pi pi"): ("beam", "beam-1.0"),
            ("reflection/Beam-1.0-501B-A23B:xhigh", "generic beam"): ("beam", "beam-1.0"),
            ("reflection-beam", "glm glm"): ("beam", "beam"),
            ("reflection/beam:free", "commandcode commandcode"): ("beam", "beam"),
            ("", "beam"): ("beam", "beam-unknown"),
        }
        for (model, hint), want in cases.items():
            self.assertEqual(model_key(model, hint), want, (model, hint))
            self.assertEqual(
                run_model_key({"model": model or None, "tier": hint.split()[0], "source": hint.split()[-1]}),
                want[1],
                (model, hint),
            )

    def test_tool_key_for_beam_pi_generic_and_commandcode_rows(self):
        for run in (
            {"source": "pi", "tier": "pi", "model": "reflection/beam:free"},
            {"source": "pi", "tier": "pi", "model": "reflection/Beam-1.0-501B-A23B"},
            {"source": "generic", "tier": "beam", "model": "reflection/Beam-1.0-501B-A23B:xhigh"},
            {"source": "glm", "tier": "glm", "model": "reflection-beam"},
            {"source": "commandcode", "tier": "commandcode", "model": "reflection/beam:free"},
        ):
            self.assertEqual(_tool_key(run), "beam", run)
            self.assertEqual(_feed_tool_key(run), "beam", run)
        both = {"source": "commandcode", "tier": "commandcode", "model": "minimax/minimax-m3.1-flash:free"}
        self.assertEqual(_tool_key(both), "commandcode")
        self.assertEqual(_feed_tool_key(both), "commandcode")
        deepseek = {"source": "pi", "tier": "deepseek", "model": "river/deepseek-ai/DeepSeek-V4.1-Flash-1017"}
        self.assertEqual(_tool_key(deepseek), "deepseek")
        self.assertEqual(_feed_tool_key(deepseek), "deepseek")

    def test_grok_build_tiers_count_under_their_model_family(self):
        # A Grok Build run carries source glm plus its registry tier. The
        # per-harness totals count it under the family its model belongs to
        # (deepseek / glm / beam), never dropping it into "other". A
        # grok-4.7 run counts as grok (the Grok lane), never glm, so the
        # pulse and tiles read it beside the cursor-agent Grok runs.
        rows = {
            ("deepseek-flash", "deepseek-flash"): "deepseek",
            ("glm-flash", "glm-5.3-flash"): "glm",
            ("glm", "glm-5.3"): "glm",
            ("beam", "reflection-beam"): "beam",
            ("grok-build-47", "grok-4.7"): "grok",
            ("grok-build-47", "grok-4.7-build"): "grok",
        }
        for (tier, model), want in rows.items():
            run = {"source": "glm", "tier": tier, "model": model}
            self.assertEqual(_tool_key(run), want, run)
            self.assertEqual(_feed_tool_key(run), want, run)
        # A row with no tier column but a DeepSeek model still counts as deepseek.
        legacy = {"source": "glm", "tier": "glm", "model": "deepseek-flash"}
        self.assertEqual(_tool_key(legacy), "deepseek")
        self.assertEqual(_feed_tool_key(legacy), "deepseek")
        # A recorded pi tier is a pi run, counted by model family.
        pi_ds = {"source": "pi", "tier": "pi-deepseek", "model": "river/deepseek-ai/DeepSeek-V4.1-Flash-1017"}
        self.assertEqual(_tool_key(pi_ds), "deepseek")
        self.assertEqual(_tool_key({"source": "pi", "tier": "pi-beam", "model": "reflection/Beam-1.0-501B-A23B"}), "beam")

    def test_cursor_agent_grok_reads_grok_4_7_everywhere(self):
        # The cursor-agent Grok path (launch_grok.sh) records the bracketed
        # 500k id or the short high id. Both group under the grok-4.7 model
        # key, display Grok 4.7, price from the catalog, and count in the
        # Grok lane beside the Grok Build runs.
        for model in (
            "grok-4.7[context=500k,reasoning_effort=high,fast=false]",
            "grok-4.7-high",
        ):
            run = {"source": "grok", "tier": "grok", "model": model}
            self.assertEqual(run_model_key(run), "grok-4.7", model)
            self.assertEqual(model_name("grok-4.7"), "Grok 4.7")
            self.assertIsNotNone(cost(model, 100000, 5000, 80000, 0), model)
            self.assertEqual(_tool_key(run), "grok", model)
            self.assertEqual(_feed_tool_key(run), "grok", model)


class KimiFamilyTest(unittest.TestCase):
    """Morph serves Kimi K3.1 under morph-kimik31*; it is a first-class family."""

    MODELS = ("morph/morph-kimik31", "morph/morph-kimik31:low", "morph-kimik31", "kimi-k3.1", "kimi-k3")

    def test_kimi_ids_map_to_the_kimi_family(self):
        for model in self.MODELS:
            self.assertEqual(model_key(model), ("kimi", "kimi-k3.1"), model)
            self.assertEqual(model_name(model), "Kimi K3.1", model)
            self.assertEqual(full_name(model), "Kimi K3.1", model)

    def test_kimi_tool_lane_in_pi_and_grok_build(self):
        self.assertIn("kimi", TOOL_KEYS)
        for run in (
            {"source": "pi", "tier": "pi-kimi", "model": "morph/morph-kimik31"},
            {"source": "pi", "tier": "pi", "model": "morph/morph-kimik31:low"},
            {"source": "glm", "tier": "kimi-k3.1", "model": "morph/morph-kimik31"},
            {"source": "glm", "tier": "glm", "model": "morph/morph-kimik31"},
        ):
            self.assertEqual(_tool_key(run), "kimi", run)
            self.assertEqual(_feed_tool_key(run), "kimi", run)

    def test_kimi_harness_stays_pi_and_grok_build(self):
        self.assertEqual(harness_of({"source": "pi", "tier": "pi-kimi", "model": "morph/morph-kimik31"}), "pi")
        self.assertEqual(harness_of({"source": "glm", "tier": "kimi-k3.1", "model": "morph/morph-kimik31"}), "grok-cli")

    def test_kimi_prices_from_the_morph_catalog(self):
        self.assertAlmostEqual(cost("morph/morph-kimik31", 1_000_000, 1_000_000, 0, 0), 16.5, places=9)

    def test_models_js_kimi_family(self):
        script = (
            "const fs=require('fs');"
            "global.window=globalThis;"
            "eval(fs.readFileSync(process.argv[1],'utf8'));"
            "const assert=require('assert');"
            "const ADM=window.ADM;"
            "assert.deepStrictEqual(ADM.keyOf('morph/morph-kimik31'),['kimi','kimi-k3.1']);"
            "assert.deepStrictEqual(ADM.keyOf('morph/morph-kimik31:low'),['kimi','kimi-k3.1']);"
            "assert.deepStrictEqual(ADM.keyOf('kimi-k3'),['kimi','kimi-k3.1']);"
            "assert.strictEqual(ADM.nameOf('morph/morph-kimik31'),'Kimi K3.1');"
            "assert.strictEqual(ADM.nameOf('kimi-k3.1'),'Kimi K3.1');"
            "assert.strictEqual(ADM.fullName('morph/morph-kimik31'),'Kimi K3.1');"
            "assert.strictEqual(ADM.famOf('kimi-k3.1'),'kimi');"
            "assert.strictEqual(ADM.FAM.kimi.hue,'--s12');"
            "assert.deepStrictEqual(ADM.FAM.kimi.order,['kimi-k3.1']);"
            "assert.strictEqual(ADM.FAMS.indexOf('kimi'),ADM.FAMS.indexOf('beam')+1);"
            "console.log('models kimi family proof ok');"
        )
        proc = subprocess.run(
            ["node", "-e", script, str(STATIC / "models.js")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("models kimi family proof ok", proc.stdout)


class HarnessTest(unittest.TestCase):
    def test_harness_of_reads_source_and_generic_tier(self):
        cases = {
            ("claude-main", "opus"): "claude",
            ("muse", "muse"): "muse",
            ("grok", "grok"): "cursor",
            ("cursor", "grok"): "cursor",
            ("glm", "glm"): "grok-cli",
            ("pi", "beam"): "pi",
            ("pi", "deepseek"): "pi",
            ("commandcode", "commandcode"): "commandcode",
            ("codex", "codex"): "codex",
            ("codex-exec", "codex"): "codex",
            ("dagster", ""): "dagster",
            ("generic", "generic"): "generic",
            ("generic", "beam"): "generic",
            ("generic", "grok"): "cursor",
            ("generic", "opus"): "claude",
            ("generic", "glm"): "grok-cli",
            ("weird", ""): "weird",
            # Grok Build runs record harness "grok", never "other".
            ("glm", "deepseek-flash"): "grok-cli",
            ("glm", "glm-flash"): "grok-cli",
        }
        for (source, tier), want in cases.items():
            self.assertEqual(harness_of({"source": source, "tier": tier}), want, (source, tier))
        self.assertEqual(HARNESS_NAMES["grok-cli"], "Grok Build")
        self.assertEqual(HARNESS_NAMES["commandcode"], "Command Code")
        self.assertEqual(HARNESS_NAMES["pi"], "pi")

    def test_recorded_harness_wins_and_grok_reads_grok_build(self):
        for harness in ("grok", "grok-cli"):
            run = {"source": "glm", "tier": "deepseek-flash", "model": "deepseek-flash", "harness": harness}
            self.assertEqual(harness_of(run), "grok-cli")
        self.assertEqual(HARNESS_NAMES["grok"], "Grok Build")
        # A recorded harness on a pi row keeps the pi harness (the launcher
        # knows the CLI it started) and a junk value never wins.
        self.assertEqual(harness_of({"source": "pi", "tier": "pi-beam", "harness": "pi"}), "pi")
        self.assertEqual(harness_of({"source": "glm", "tier": "glm", "harness": "other"}), "grok-cli")

    def test_beam_runs_report_pi_harness_with_beam_model(self):
        run = {"source": "pi", "tier": "beam", "model": "reflection/Beam-1.0-501B-A23B:xhigh"}
        self.assertEqual(harness_of(run), "pi")
        self.assertEqual(run_model_key(run), "beam-1.0")


class BeamJsTests(unittest.TestCase):
    def test_models_js_harness_and_series(self):
        script = (
            "const fs=require('fs');"
            "global.window=globalThis;"
            "eval(fs.readFileSync(process.argv[1],'utf8'));"
            "const assert=require('assert');"
            "const ADM=window.ADM;"
            "assert.strictEqual(ADM.harnessOf({source:'pi',tier:'beam'}),'pi');"
            "assert.strictEqual(ADM.harnessOf({source:'pi',tier:'beam',harness:'pi'}),'pi');"
            "assert.strictEqual(ADM.harnessOf({source:'commandcode',tier:'commandcode'}),'commandcode');"
            "assert.strictEqual(ADM.harnessOf({source:'glm',tier:'glm'}),'grok-cli');"
            "assert.strictEqual(ADM.harnessOf({source:'generic',tier:'beam'}),'generic');"
            "assert.strictEqual(ADM.harnessOf({source:'generic',tier:'grok'}),'cursor');"
            "assert.strictEqual(ADM.harnessOf({source:'codex-exec',tier:'codex'}),'codex');"
            "assert.strictEqual(ADM.harnessOf({source:'weird',tier:''}),'weird');"
            "assert.strictEqual(ADM.harnessOf({source:'glm',tier:'deepseek-flash',harness:'grok'}),'grok-cli');"
            "assert.strictEqual(ADM.harnessOf({source:'glm',tier:'deepseek-flash',model:'deepseek-flash'}),'grok-cli');"
            "assert.strictEqual(ADM.harnessOf({source:'glm',tier:'glm',harness:'other'}),'grok-cli');"
            "assert.strictEqual(ADM.harnessName('grok'),'Grok Build');"
            "assert.strictEqual(ADM.harnessName('grok-cli'),'Grok Build');"
            "assert.strictEqual(ADM.harnessName('pi'),'pi');"
            "assert.strictEqual(ADM.seriesName('beam-1.0@pi'),'Beam 1.0 \\u00B7 pi');"
            "assert.strictEqual(ADM.seriesName('beam@commandcode'),'Beam \\u00B7 Command Code');"
            "assert.strictEqual(ADM.seriesName('deepseek-flash@pi'),'DeepSeek V4.1 Flash \\u00B7 pi');"
            "assert.strictEqual(ADM.seriesName('deepseek-flash@grok-cli'),'DeepSeek V4.1 Flash \\u00B7 Grok Build');"
            "assert.strictEqual(ADM.seriesName('beam-1.0'),'Beam 1.0');"
            "assert.deepStrictEqual(ADM.splitSeries('beam-1.0@pi'),{model:'beam-1.0',harness:'pi'});"
            "var sibs=['beam-1.0@pi','beam-1.0@commandcode'];"
            "var single=ADM.seriesColor('beam-1.0@pi',['beam-1.0@pi']);"
            "assert.strictEqual(single,ADM.colorOf('beam-1.0'));"
            "var a=ADM.seriesColor('beam-1.0@pi',sibs),b=ADM.seriesColor('beam-1.0@commandcode',sibs);"
            "assert.notStrictEqual(a,b);"
            "assert.ok(a.indexOf('--s11')>=0 && b.indexOf('--s11')>=0);"
            "assert.deepStrictEqual(ADM.sortSeries(['deepseek-flash@pi','beam-1.0@pi']),['deepseek-flash@pi','beam-1.0@pi']);"
            "assert.deepStrictEqual(ADM.sortSeries(['beam-1.0@pi','beam-1.0@commandcode']),['beam-1.0@commandcode','beam-1.0@pi']);"
            "assert.deepStrictEqual(ADM.FAM.beam.order,['beam-1.0','beam']);"
            "console.log('models harness proof ok');"
        )
        proc = subprocess.run(
            ["node", "-e", script, str(STATIC / "models.js")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("models harness proof ok", proc.stdout)

    def test_models_js_beam_family(self):
        script = (
            "const fs=require('fs');"
            "global.window=globalThis;"
            "eval(fs.readFileSync(process.argv[1],'utf8'));"
            "const assert=require('assert');"
            "const keyOf=window.ADM.keyOf;"
            "assert.deepStrictEqual(keyOf('reflection/beam:free','pi pi'),['beam','beam']);"
            "assert.deepStrictEqual(keyOf('reflection/Beam-1.0-501B-A23B','pi pi'),['beam','beam-1.0']);"
            "assert.deepStrictEqual(keyOf('reflection/Beam-1.0-501B-A23B:xhigh','generic beam'),['beam','beam-1.0']);"
            "assert.deepStrictEqual(keyOf('reflection-beam','glm glm'),['beam','beam']);"
            "assert.deepStrictEqual(keyOf('reflection/beam:free','commandcode commandcode'),['beam','beam']);"
            "assert.deepStrictEqual(keyOf('','beam'),['beam','beam-unknown']);"
            "assert.deepStrictEqual(keyOf('','commandcode'),['commandcode','commandcode-unknown']);"
            "assert.strictEqual(window.ADM.nameOf('beam-1.0'),'Beam 1.0');"
            "assert.strictEqual(window.ADM.nameOf('beam'),'Beam');"
            "assert.strictEqual(window.ADM.nameOf('poolside/laguna-s-2.1-free'),'Laguna S 2.1');"
            "assert.strictEqual(window.ADM.nameOf('stealth/glyph-cluster:free'),'Glyph Cluster');"
            "assert.strictEqual(window.ADM.famOf('beam-1.0'),'beam');"
            "assert.strictEqual(window.ADM.FAMS.indexOf('beam'),window.ADM.FAMS.indexOf('deepseek')+1);"
            "assert.strictEqual(window.ADM.FAM.commandcode.order.indexOf('reflection/beam:free'),-1);"
            "assert.strictEqual(window.ADM.FAM.beam.hue,'--s11');"
            "console.log('models beam family proof ok');"
        )
        proc = subprocess.run(
            ["node", "-e", script, str(STATIC / "models.js")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("models beam family proof ok", proc.stdout)


class DisplayNameTest(unittest.TestCase):
    """Every live model id reads as the short display name, in JS and Python.

    ``keyOf``/``model_key`` keys are pinned elsewhere and must not move;
    this table pins only the rendered strings, so the server mirror
    (``dash/models.py``) cannot drift from ``static/models.js``.
    """

    table = {
        "claude-haiku-5-5": "Claude Haiku 5.5",
        "claude-opus-5-5": "Claude Opus 5.5",
        "claude-fable-5-1": "Claude Fable 5.1",
        "muse": "muse Spark 1.3",
        "muse-spark-1.3-contributor": "muse Spark 1.3",
        "muse-ember-1.0": "muse Ember 1.0",
        "muse-ember-1.1-contributor": "muse Ember 1.1",
        "reflection/Beam-1.0-501B-A23B": "Beam 1.0",
        "gpt-6-luna": "GPT-6 Luna",
        "gpt-6.1-sol": "GPT-6.1 Sol",
        "deepseek/deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
        "deepseek/deepseek-v4-pro": "DeepSeek V4 Pro",
        "minimax/minimax-m3.1-flash:free": "MiniMax M3.1 Flash",
        "ornith/ornith-1.5-122b:free": "Ornith 1.5",
        "poolside/laguna-s-2.1-free": "Laguna S 2.1",
        "stealth/glyph-cluster:free": "Glyph Cluster",
        "grok-4.7[context=500k,reasoning_effort=high,fast=false]": "Grok 4.7",
        "composer-2.5": "Composer 2.5",
        "glm-5.3-flash": "GLM 5.3 Flash",
        "deepseek-flash": "DeepSeek V4.1 Flash",
        "deepseek-v4-pro": "DeepSeek V4 Pro",
        "grok-4.7": "Grok 4.7",
        "grok-4.7:off": "Grok 4.7",
        "grok-4.7:minimal": "Grok 4.7",
        "grok-4.7:low": "Grok 4.7",
        "grok-4.7:medium": "Grok 4.7",
        "grok-4.7:high": "Grok 4.7",
        "grok-4.7:xhigh": "Grok 4.7",
        "grok-4.7:max": "Grok 4.7",
        "beam-1.0": "Beam 1.0",
        "beam": "Beam",
        "haiku": "Haiku",
        "muse-spark-1.3": "muse Spark 1.3",
        "muse-wonder-1.0": "muse Wonder 1.0",
        "reflection/beam:free": "Beam",
        "river/deepseek-ai/DeepSeek-V4.1-Flash-1017": "DeepSeek V4.1 Flash",
        "reflection/Beam-1.0-501B-A23B:xhigh": "Beam 1.0",
        "gpt-reserve": "GPT Reserve",
        "other": "Other",
        "": "",
        "codex-unknown": "model not recorded",
        "glm-unknown": "model not recorded",
        "dagster:some_job": "some_job",
        "mimo-v2": "Mimo V2",
        "foo/bar-9:free": "Bar 9",
        "deepseek-v4-flash": "DeepSeek V4.1 Flash",
        "deepseek-v4-flash-vision-exp": "DeepSeek V4.1 Flash",
        "river/deepseek-ai/DeepSeek-V4.1-Flash-1017": "DeepSeek V4.1 Flash",
        "river/zai-org/GLM-5.3-Flash": "GLM 5.3 Flash",
    }

    full_table = {
        "claude-haiku-5-5": "Claude Haiku 5.5",
        "reflection/Beam-1.0-501B-A23B": "Beam 1.0",
        "deepseek/deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
        "minimax/minimax-m3.1-flash:free": "Command Code · MiniMax M3.1 Flash",
        "grok-4.7": "Cursor · Grok 4.7",
        "haiku": "Claude · Haiku",
        "beam": "Beam",
        "": "model not recorded",
        "codex-unknown": "Codex · model not recorded",
        "glm-unknown": "GLM · model not recorded",
        "dagster:some_job": "Dagster · some_job",
        "mimo-v2": "Other · Mimo V2",
        "foo/bar-9:free": "Other · Bar 9",
        "deepseek-v4-flash": "DeepSeek V4.1 Flash",
        "deepseek-v4-flash-vision-exp": "DeepSeek V4.1 Flash",
        "river/deepseek-ai/DeepSeek-V4.1-Flash-1017": "DeepSeek V4.1 Flash",
        "river/zai-org/GLM-5.3-Flash": "GLM 5.3 Flash",
    }

    def test_models_js_display_names(self):
        import json

        script = (
            "const fs=require('fs');"
            "global.window=globalThis;"
            "eval(fs.readFileSync(process.argv[1],'utf8'));"
            "const assert=require('assert');"
            "const table=JSON.parse(process.argv[2]);"
            "for (const [id, want] of Object.entries(table)) {"
            "  assert.strictEqual(window.ADM.nameOf(id), want, id);"
            "}"
            "const full=JSON.parse(process.argv[3]);"
            "for (const [id, want] of Object.entries(full)) {"
            "  assert.strictEqual(window.ADM.fullName(id), want, id);"
            "}"
            "assert.strictEqual(window.ADM.seriesName('deepseek-flash@commandcode'),'DeepSeek V4.1 Flash \\u00B7 Command Code');"
            "assert.strictEqual(window.ADM.seriesName('minimax/minimax-m3.1-flash:free@commandcode'),'MiniMax M3.1 Flash \\u00B7 Command Code');"
            "assert.strictEqual(window.ADM.seriesName('beam-1.0@pi'),'Beam 1.0 \\u00B7 pi');"
            "assert.strictEqual(window.ADM.nameOf('muse-unknown'),'model not recorded');"
            "console.log('models display names proof ok');"
        )
        proc = subprocess.run(
            ["node", "-e", script, str(STATIC / "models.js"), json.dumps(self.table), json.dumps(self.full_table)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("models display names proof ok", proc.stdout)

    def test_models_py_display_names(self):
        for model_id, want in self.table.items():
            self.assertEqual(model_name(model_id), want, model_id)
        for model_id, want in self.full_table.items():
            self.assertEqual(full_name(model_id), want, model_id)
        self.assertEqual(model_name("muse-unknown"), "model not recorded")


class LaunchEchoTest(unittest.TestCase):
    def test_manifest_echo_with_a_twin_is_dropped(self):
        real = {"run_id": "grok:chat:g-cut", "label": "g-cut", "source": "grok", "status": "done", "started_at": 1000.0, "ended_at": 1200.0}
        echo = {"run_id": "grok:sess:cursor/g-cut", "label": "g-cut", "source": "grok", "status": "unknown", "started_at": 1005.0, "ended_at": None, "clock_source": "manifest", "out_bytes": 0}
        alone = dict(echo, run_id="grok:sess:cursor/solo", label="solo")
        late = dict(echo, run_id="grok:sess:cursor/g-cut-later", started_at=5000.0)
        real["clock_source"] = "transcript"
        done_echo = dict(echo, run_id="grok:sess:cursor/g-cut-2", status="done", ended_at=1200.0, out_bytes=900, verdict="PASS")
        kept = [row["run_id"] for row in _drop_launch_echoes([real, echo, done_echo, alone, late])]
        self.assertEqual(kept, [real["run_id"], alone["run_id"], late["run_id"]])
        self.assertEqual(real["verdict"], "PASS")

    def test_wrapper_with_the_same_label_is_not_a_twin(self):
        wrapper = {"run_id": "claude-workflow:s:wf/a", "label": "ws4-WS4.3-deal-sql", "source": "claude-workflow", "status": "running", "started_at": 1000.0, "ended_at": None, "clock_source": "transcript"}
        worker = {"run_id": "muse:u:ws4-WS4.3-deal-sql", "label": "ws4-WS4.3-deal-sql", "source": "muse", "status": "running", "started_at": 1010.0, "ended_at": None, "clock_source": "manifest", "pid": 9}
        kept = [row["run_id"] for row in _drop_launch_echoes([wrapper, worker])]
        self.assertEqual(kept, [wrapper["run_id"], worker["run_id"]])


class OneRunPerProcessTest(unittest.TestCase):
    def test_same_label_and_pid_keeps_the_real_row(self):
        ghost = {"run_id": "grok:a:job", "label": "job", "status": "running", "pid": 7, "model": None, "out_bytes": None, "clock_source": "transcript", "source": "grok", "started_at": 1.0}
        real = dict(ghost, run_id="grok:b:job", model="grok-4.7-xhigh", out_bytes=900)
        other = dict(ghost, run_id="grok:c:other", label="other", pid=8)
        kept = [row["run_id"] for row in _drop_launch_echoes([ghost, real, other])]
        self.assertEqual(kept, ["grok:b:job", "grok:c:other"])


if __name__ == "__main__":
    unittest.main()
