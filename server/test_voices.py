"""Voice routing and cross-brand guards, fully offline.

The point of these tests is what the old silent fallbacks could not promise:
a bare voice reaches the brand that owns it, a known voice at the wrong brand
is refused *before* anything is sent, and refused calls make zero requests.
Like the other suites here, every network path is mocked; nothing leaves the
machine and no key other than synthetic "fake" tokens is ever read.

Run: python -B -m unittest -v server.test_voices
"""
import base64
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("mb_voices", ROOT / "media_bridge.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class FakeResponse:
    def __init__(self, payload, ctype="application/json"):
        self.payload = json.dumps(payload).encode()
        self.headers = {"Content-Type": ctype}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload


class FakeBinary(FakeResponse):
    def __init__(self, payload, ctype):
        self.payload = payload
        self.headers = {"Content-Type": ctype}


class VoiceRoutingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch.object(m, "OUT_DIR", Path(self.tmp.name)).start()
        env = {name: "fake" for name in m.KEY_NAMES}
        patch.dict(os.environ, env, clear=True).start()
        self.config = patch.object(m, "runtime_config", return_value={})
        self.config.start()
        # the ledger is another suite's concern; keep these tests off disk
        patch.object(m, "budget_preflight", lambda cost: None).start()
        patch.object(m, "budget_block", lambda *a: None).start()
        patch.object(m, "budget_record", lambda *a: 0.0).start()
        self.sent = []
        audio = base64.b64encode(b"fake-wav-bytes").decode()

        def fake_urlopen(req, timeout=None):
            if not req.data:  # the qwen audio download
                return FakeBinary(b"RIFFWAVEfake", "audio/wav")
            body = json.loads(req.data.decode("utf-8"))
            self.sent.append((req.full_url, body))
            if "chat/completions" in req.full_url:
                return FakeResponse({"choices": [{"message": {"audio": {"data": audio}}}]})
            if "SpeechSynthesizer" in req.full_url or "multimodal-generation" in req.full_url:
                return FakeResponse({"output": {"audio": {"url": "https://mock.invalid/a.wav"}}})
            return FakeResponse({"base_resp": {"status_code": 0}, "data": {"audio": "00ff"}})

        patch.object(m, "urlopen", side_effect=fake_urlopen).start()
        self.addCleanup(patch.stopall)

    def synth(self, **extra):
        args = {"text": "你好"}
        args.update(extra)
        return m.t_synthesize(args)

    def bad_request(self, **extra):
        with self.assertRaises(m.TargetError) as ctx:
            self.synth(**extra)
        self.assertEqual(ctx.exception.code, "bad_request", str(ctx.exception))
        self.assertEqual(self.sent, [], "refusal must not send a request")
        return ctx.exception


class CatalogueTests(VoiceRoutingCase):
    def test_catalogue_covers_every_synthesize_brand(self):
        served = {p for spec in m.VOICE_FAMILIES.values() for p in spec["providers"]}
        self.assertEqual(served, set(m.DISPATCH["synthesize"]))
        for name, spec in m.VOICE_FAMILIES.items():
            ids = [vid for vid, _ in spec["voices"]]
            self.assertEqual(len(ids), len(set(ids)), f"dup id in {name}")
        self.assertEqual(m.voice_families("冰糖"), ("xiaomi",))
        # case matters: DeepSeek stella and Qwen3 Stella are different voices
        self.assertEqual(m.voice_families("stella"), ("deepseek",))
        self.assertEqual(m.voice_families("Stella"), ("qwen3-tts",))
        self.assertGreaterEqual(sum(len(s["voices"]) for s in m.VOICE_FAMILIES.values()), 150)


class RoutingTests(VoiceRoutingCase):
    def test_bare_voice_routes_to_its_owner_not_the_chain_default(self):
        result = self.synth(voice="冰糖")
        self.assertEqual(result["provider"], "xiaomi")
        self.assertEqual(result["voice_routed"]["provider"], "xiaomi")
        url, body = self.sent[0]
        self.assertIn("xiaomimimo", url)
        self.assertEqual(body["audio"]["voice"], "冰糖")

    def test_minimax_voice_takes_the_first_available_brand_of_its_family(self):
        result = self.synth(voice="female-shaonv")
        self.assertEqual(result["provider"], "minimax-plan")
        self.config.stop()
        self.config = patch.object(m, "runtime_config", return_value={"disabled": ["minimax-plan"]})
        self.config.start()
        result = self.synth(voice="female-shaonv")
        self.assertEqual(result["provider"], "minimax-payg")

    def test_deepseek_voice_routes_without_touching_the_model_field(self):
        result = self.synth(voice="tide")
        self.assertEqual(result["provider"], "deepseek")
        self.assertNotIn("model", result)
        url, body = self.sent[0]
        self.assertIn("/v1/tools/tts", url)
        self.assertEqual(body["voice_id"], "tide")
        self.assertNotIn("model", body)

    def test_qwen3_voice_routes_together_with_its_model(self):
        result = self.synth(voice="Cherry")
        self.assertEqual((result["provider"], result["model"]), ("qwen-payg", "qwen3-tts-flash"))
        self.assertEqual(result["voice_routed"]["model"], "qwen3-tts-flash")
        url, body = self.sent[0]
        self.assertIn("multimodal-generation", url)
        self.assertEqual(body["input"]["voice"], "Cherry")

    def test_cosyvoice_voice_routes_to_the_endpoint_that_has_it(self):
        result = self.synth(voice="longanyang")
        self.assertEqual(result["provider"], "qwen-payg")
        self.assertEqual(result["model"], "cosyvoice-v3-flash")
        url, _ = self.sent[0]
        self.assertIn("SpeechSynthesizer", url)

    def test_plan_family_voice_routes_to_the_plan_default_model(self):
        result = self.synth(voice="longanhuan_v3.6")
        self.assertEqual(result["provider"], "qwen-plan")
        self.assertEqual(result["model"], "qwen-audio-3.0-tts-plus")
        self.assertEqual(self.sent[0][1]["input"]["voice"], "longanhuan_v3.6")

    def test_id_shared_by_two_brands_is_refused_with_both_named(self):
        err = self.bad_request(voice="Mia")
        self.assertIn("小米", str(err))
        self.assertIn("Qwen3", str(err))

    def test_owner_without_credentials_or_disabled_still_explains_itself(self):
        self.config.stop()
        self.config = patch.object(m, "runtime_config", return_value={"disabled": ["xiaomi"]})
        self.config.start()
        err = self.bad_request(voice="冰糖")
        # routing fell through to the chain default; that adapter refuses with the owner
        self.assertEqual(err.provider, "minimax-plan")
        self.assertIn("小米", str(err))

    def test_unlisted_voice_keeps_the_old_chain_behaviour(self):
        result = self.synth(voice="my-clone-voice-77")
        self.assertEqual(result["provider"], "minimax-plan")
        self.assertNotIn("voice_routed", result)
        self.assertEqual(self.sent[0][1]["voice_setting"]["voice_id"], "my-clone-voice-77")


class CrossBrandTests(VoiceRoutingCase):
    def test_explicit_wrong_brand_is_refused_and_points_home(self):
        err = self.bad_request(provider="xiaomi", voice="female-shaonv")
        self.assertIn("minimax-plan", str(err))

    def test_deepseek_refuses_anything_outside_its_two_voices(self):
        err = self.bad_request(provider="deepseek", voice="冰糖")
        self.assertIn("stella", str(err))
        self.assertIn("tide", str(err))
        self.assertIn("小米", str(err))  # names who actually owns 冰糖
        self.bad_request(provider="deepseek", voice="nonsense")  # unlisted: still refused

    def test_page_configured_voice_still_flows(self):
        self.config.stop()
        self.config = patch.object(m, "runtime_config", return_value={"voices": {"deepseek": "tide"}})
        self.config.start()
        result = self.synth(provider="deepseek")
        self.assertEqual(result["voice_used"], "tide")
        self.assertEqual(self.sent[0][1]["voice_id"], "tide")

    def test_qwen_family_mismatch_is_refused_with_the_fixing_model(self):
        err = self.bad_request(provider="qwen-payg", voice="Cherry")  # default model is 3.1
        self.assertIn("qwen3-tts-flash", str(err))

    def test_new_vendor_voices_still_pass_untouched(self):
        # forward compatibility: the catalogue is not a whitelist for its own brand
        result = self.synth(provider="xiaomi", voice="某新上线音色")
        self.assertEqual(self.sent[0][1]["audio"]["voice"], "某新上线音色")
        self.assertEqual(result["voice_used"], "某新上线音色")

    def test_deepseek_billed_length_gate_weights_hanzi(self):
        # 6,000 Han = 12,000 billed chars: the generic 10,000-character gate lets it
        # through, the documented weighting must not (guide: tts limits).
        err = self.bad_request(provider="deepseek", text="汉" * 6000)
        self.assertIn("billed", str(err))
        result = self.synth(provider="deepseek", text="汉" * 5000)  # 10,000 billed: exactly allowed
        self.assertEqual(result["provider"], "deepseek")

    def test_deepseek_estimate_uses_the_documented_price(self):
        # 20 Han = 40 billed chars at 1.5 yuan per 10,000: the old code billed this
        # as the unknown-provider upper bound 0.0005/字 = 0.01 instead of 0.006.
        self.assertAlmostEqual(m.estimate_cost("synthesize", "deepseek", None, {"text": "汉" * 20}), 0.006)


class ToolSurfaceTests(VoiceRoutingCase):
    def test_list_voices_answers_offline_and_filters(self):
        out = m.t_list_voices({})
        self.assertEqual(len(out["families"]), len(m.VOICE_FAMILIES))
        self.assertEqual(out["total"], sum(len(f["voices"]) for f in out["families"]))
        only = m.t_list_voices({"provider": "xiaomi"})
        self.assertEqual([f["family"] for f in only["families"]], ["xiaomi"])
        self.assertTrue(any(v["id"] == "冰糖" for v in only["families"][0]["voices"]))
        hits = m.t_list_voices({"provider": "xiaomi", "query": "苏打"})
        self.assertEqual(hits["total"], 1)
        self.assertEqual(hits["families"][0]["voices"][0]["id"], "苏打")
        self.assertEqual(self.sent, [])

    def test_schema_advertises_the_new_contract(self):
        tools = {t["name"]: t for t in m.TOOLS}
        self.assertIn("list_voices", tools)
        self.assertTrue(m.tool_available("list_voices"))
        desc = tools["synthesize"]["inputSchema"]["properties"]["voice"]["description"]
        self.assertIn("list_voices", desc)
        self.assertIn("冰糖", desc)
        self.assertIn("stella", desc)
        self.assertIsNone(m.TOOL_CAPABILITY["list_voices"])
        self.assertIs(m.HANDLERS["list_voices"], m.t_list_voices)


if __name__ == "__main__":
    unittest.main()
