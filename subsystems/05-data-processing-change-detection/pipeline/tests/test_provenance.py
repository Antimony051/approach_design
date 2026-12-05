import unittest

from provenance import compare, software


class ProvenanceTests(unittest.TestCase):
    def test_software_names_the_commit_and_packages(self):
        record = software()
        self.assertRegex(record["git_commit"], "^[0-9a-f]{40}$")
        self.assertIsInstance(record["git_dirty"], bool)
        self.assertEqual(set(record["packages"]), {"numpy", "scipy", "opencv"})

    def test_findings_flag_a_replay_from_other_source(self):
        current = {"git_commit": "a" * 40, "git_dirty": False, "packages": {"numpy": "1"}}
        self.assertEqual(compare(current, dict(current)), [])
        self.assertEqual(compare(current, {**current, "git_commit": "b" * 40}), ["REPLAY_COMMIT_DIFFERS"])
        self.assertEqual(compare(current, None), ["REPLAY_SOFTWARE_UNRECORDED"])
        self.assertEqual(compare({**current, "git_dirty": True}, {**current, "packages": {"numpy": "2"}}),
                         ["UNCOMMITTED_SOURCE", "REPLAY_PACKAGES_DIFFER"])
