"""Regression checks for model-facing vocabulary and conservative semantic validation."""
import copy
import unittest

from comfy_orchestrator import prompt_lexicon as lex
from comfy_orchestrator.parameters import OrchestratorError


def pairs(tags, natural, tag_negative="", natural_negative=""):
    return {"tags":{"positive_prompt":tags,"negative_prompt":tag_negative},
            "natural":{"positive_prompt":natural,"negative_prompt":natural_negative}}


SCENE={"entities":[{"id":"p1","kind":"subject"}]}
CAMERA={"azimuth":"right","elevation":"low","shot_size":"full"}


class PromptLexiconTests(unittest.TestCase):
    def test_wai_aliases_preserve_meaning_weights_and_requested_style(self):
        value=pairs("1girl, long twin tails, white hair, pale pink hair, soft impression, curvy lines, right azimuth, low elevation, (blue uniform, gold trim:1.2), long hair",
                    "A person stands before a mirror. The scene is captured from a low elevation at a right azimuth angle.",
                    "heavy shadows","mismatched reflection")
        before=copy.deepcopy(value)
        got=lex.normalize_pairs(value,profile="sdxl_tags_v2",camera=CAMERA)
        tags=got["tags"]["positive_prompt"]
        self.assertIn("twintails",tags)
        self.assertEqual(tags.count("long hair"),1)
        self.assertIn("pale pink hair",tags)
        self.assertIn("soft impression, curvy lines",tags)
        self.assertIn("(blue uniform, gold trim:1.2)",tags)
        self.assertIn("view from subject's right side",tags)
        self.assertIn("from below",tags)
        self.assertNotIn("azimuth",tags)
        self.assertIn("from a low angle, viewed from the subject's right side",got["natural"]["positive_prompt"])
        self.assertEqual(got["tags"]["negative_prompt"],"heavy shadows")
        self.assertEqual(lex.normalize_pairs(got,profile="sdxl_tags_v2",camera=CAMERA),got)
        self.assertEqual(value,before)

    def test_qwen_prose_does_not_modify_ambiguous_attributes(self):
        value=pairs("long twin tails, white hair","A person has long white and pale pink twin tails. The camera captures the scene from a low elevation at a right azimuth angle.")
        got=lex.normalize_pairs(value,profile="qwen21_natural_v1",camera=CAMERA)
        self.assertEqual(got["tags"],value["tags"])
        self.assertIn("long white and pale pink twin tails",got["natural"]["positive_prompt"])
        self.assertNotIn("azimuth",got["natural"]["positive_prompt"])

    def test_affirmative_negative_rejected_without_dropping_requirement(self):
        for text in ("Ensure the reflection inside the mirror perfectly matches the character's pose and features without being fused with her physical body.",
                     "Make sure the entire body is visible.",
                     "Show both feet."):
            with self.subTest(text=text), self.assertRaisesRegex(OrchestratorError,"Negative"):
                lex.validate_pairs(pairs("person, mirror","A person stands by a mirror.","extra limbs",text))
        for text in ("Ensure no extra people.","Make sure the reflection does not merge with the subject.",
                     "Avoid harsh edges.","mismatched reflection, missing feet",
                     'A sign reading "Ensure good quality".'):
            with self.subTest(text=text):
                value=pairs("person, mirror","A person stands by a mirror.","extra limbs",text)
                self.assertIs(lex.validate_pairs(value),value)

    def test_exact_tag_polarity_conflict(self):
        with self.assertRaisesRegex(OrchestratorError,"同一条件"):
            lex.validate_pairs(pairs("person, blue hair","A person has blue hair.","BLUE HAIR"))
        value=pairs("person, mirror","A person stands before a mirror.","fused reflection")
        self.assertIs(lex.validate_pairs(value),value)

    def test_clear_color_conflict_only_for_single_subject(self):
        value=pairs("1girl, white hair","A person with black hair.")
        with self.assertRaisesRegex(OrchestratorError,"hair"):
            lex.validate_pairs(value,scene=SCENE)
        self.assertIs(lex.validate_pairs(value),value)
        for value in (pairs("white hair, pink hair tips","A person with pink hair."),
                      pairs("white hair","A person with silver hair."),
                      pairs("blue eyes, green eyes","A person with green eyes.")):
            self.assertIs(lex.validate_pairs(value,scene=SCENE),value)

    def test_possible_omissions_warn_without_inventing_attributes(self):
        value=pairs("round face, small chin line, petite build, white hair, small chest, looking at viewer, full body, curvy lines",
                    "A person has white hair and a round face, looking at their reflection.")
        before=copy.deepcopy(value)
        warnings=lex.semantic_warnings(value,camera=CAMERA)
        self.assertTrue(any("小さな顎" in s for s in warnings))
        self.assertTrue(any("小さな胸" in s for s in warnings))
        self.assertTrue(any("視線" in s for s in warnings))
        self.assertTrue(any("curvy lines" in s for s in warnings))
        self.assertFalse(any("全身" in s for s in warnings))
        self.assertEqual(value,before)


if __name__=="__main__":
    unittest.main()
