import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ghcr_web_cd as g
import release

SHA = "a" * 40
REF = g.manifest.IMAGE + "@sha256:" + "b" * 64
IID = "sha256:" + "c" * 64
CID = "d" * 64


class GHCRWebCDTests(unittest.TestCase):
    def test_mode_is_explicit(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "web-image-source"
            self.assertEqual(g.mode(td), "local")
            p.write_text("ghcr\n")
            self.assertEqual(g.mode(td), "ghcr")
            p.write_text("invalid")
            with self.assertRaises(g.RegistryDeferred):
                g.mode(td)

    def test_local_identity_rejects_drift(self):
        good = {"Os":"linux", "Architecture":"arm64", "Id":IID,
                "RepoDigests":[REF], "Config":{"Labels":{"org.opencontainers.image.revision":SHA}}}
        with patch.object(g, "image_metadata", return_value=good):
            self.assertEqual(g.local_identity(REF, SHA), IID)
        for key, value in (("Architecture","amd64"),("RepoDigests",[]),("Id","latest"),
                           ("Config",{"Labels":{"org.opencontainers.image.revision":"e"*40}})):
            with patch.object(g, "image_metadata", return_value={**good,key:value}):
                with self.assertRaises(ValueError):
                    g.local_identity(REF, SHA)

    def test_runtime_identity_and_rollback_reference(self):
        with patch.object(g, "service_containers", return_value=[CID]), \
             patch.object(g, "command", return_value=f"{IID} {REF} true"):
            self.assertEqual(g.inspect_service("profile.json", "web", REF, IID), 1)
        for invalid in (f"{IID} other true", f"{IID} {REF} false", f"sha256:{'e'*64} {REF} true"):
            with patch.object(g, "service_containers", return_value=[CID]), \
                 patch.object(g, "command", return_value=invalid):
                with self.assertRaises(ValueError):
                    g.inspect_service("profile.json", "web", REF, IID)

    def test_pin_scope_only(self):
        profile = {"services":{s:{"image":REF} for s in g.WEB_SERVICES}}
        profile["services"]["ticket-embeddings"]={"image":"existing"}
        candidate=g.Candidate(REF,IID,Path("web-candidate.json"),SHA)
        g.pin_profile(profile,candidate)
        self.assertTrue(all(profile["services"][s]["pull_policy"]=="never" for s in g.WEB_SERVICES))
        self.assertEqual(profile["services"]["ticket-embeddings"],{"image":"existing"})
        profile["services"]["assign"]["image"]="wrong"
        with self.assertRaises(ValueError):
            g.pin_profile(profile,candidate)

    def test_preparation_does_not_fallback_on_auth_or_publication_failure(self):
        with patch.object(g, "require_rollback_images"), \
             patch.object(g, "resolve_candidate", side_effect=ValueError("private error")), \
             patch.object(g, "command") as cmd:
            with self.assertRaisesRegex(g.RegistryDeferred,"verified GitHub publication"):
                g.prepare(".", ".", "profile.json", SHA)
            cmd.assert_not_called()

    def test_preparation_and_runtime(self):
        with patch.object(g,"require_rollback_images"),patch.object(g,"resolve_candidate",return_value={}), \
             patch.object(g.manifest,"verify_registry",return_value=REF),patch.object(g,"local_identity",return_value=IID), \
             patch.object(g,"command",side_effect=["pulled","System check identified no issues","ISOLATED_WEB_HTTP_200"]) as cmd:
            c=g.prepare(".", ".", "profile.json", SHA)
            self.assertEqual(c,g.Candidate(REF,IID,Path("web-candidate.json"),SHA))
            self.assertEqual(cmd.call_args_list[0].args,("docker","pull","--platform","linux/arm64",REF))
        with patch.object(g,"local_identity",return_value=IID),patch.object(g,"inspect_service",return_value=1) as chk:
            self.assertEqual(g.verify_runtime("profile.json",c)["services"],{s:1 for s in g.WEB_SERVICES})
            self.assertEqual(chk.call_count,7)

    def test_release_defers_before_any_build_or_production_mutation(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(release,"STATE",Path(td)),patch.object(release,"read",side_effect=[SHA,""]), \
             patch.object(release,"kube",return_value={"items":[]}),patch.object(g,"mode",return_value="ghcr"), \
             patch.object(g,"prepare",side_effect=g.RegistryDeferred("GHCR unavailable")), \
             patch.object(release,"build") as build,patch.object(release,"pipeline") as pipeline, \
             patch.object(release,"release_models") as models,patch.object(release,"compose") as compose:
            with self.assertRaises(release.ReleaseDeferred):
                release.main("previous",SHA)
            for f in (build,pipeline,models,compose):
                f.assert_not_called()


if __name__ == "__main__":
    unittest.main()
