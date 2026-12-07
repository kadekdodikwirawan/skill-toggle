import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skill_store import SUPERPOWERS_ID, SUPERPOWERS_SOURCE, SkillError, SkillStore


class Interrupted(BaseException):
    pass


class SkillStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="skill-toggle-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / "config"
        self.source = self.root / "source"
        self.destination = self.root / "destination"
        self.source.mkdir()
        self.store = SkillStore(self.config)
        self.store.set_source(SUPERPOWERS_ID, self.source)
        self.store.set_destination(self.destination)

    def make_skill(self, name, source=None):
        folder = (source or self.source) / name
        (folder / "notes" / "empty").mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
        (folder / "notes" / "data.bin").write_bytes(b"\x00\xff")
        return folder

    def superpowers(self):
        return next(pack for pack in self.store.state.packs if pack.id == SUPERPOWERS_ID)

    def toggle(self, enabled):
        self.store.set_enabled(SUPERPOWERS_ID, enabled)

    def reload(self):
        self.store = SkillStore(self.config)

    def assert_no_transaction(self):
        self.assertIsNone(self.store.state.transaction)
        self.assertEqual(list(self.root.glob(".skill-toggle-*")), [])

    def interrupt_after_first_move(self, enabled, exception=Interrupted):
        move = self.store._move

        def interrupted(source, destination):
            move(source, destination)
            raise exception("interrupted after a move")

        with patch.object(self.store, "_move", side_effect=interrupted):
            with self.assertRaises(exception):
                self.toggle(enabled)

    def test_defaults(self):
        defaults = SkillStore(self.root / "new-settings").state
        self.assertEqual(defaults.destination, str(Path.home() / ".agents" / "skills"))
        self.assertEqual(defaults.packs[0].source, SUPERPOWERS_SOURCE)
        self.assertFalse(defaults.packs[0].enabled)

    def test_two_packs_persist_and_toggle_independently(self):
        source = self.make_skill("brainstorming")
        (self.source / "readme.txt").touch()
        (self.source / "examples").mkdir()
        other_source = self.root / "second"
        self.make_skill("other-skill", other_source)
        self.store.add_pack("Second pack", other_source)
        other_id = self.store.state.packs[-1].id
        self.destination.mkdir()
        unrelated = self.destination / "unrelated"
        unrelated.mkdir()

        self.toggle(True)
        self.store.set_enabled(other_id, True)
        self.reload()
        self.assertTrue(all(pack.enabled for pack in self.store.state.packs))
        installed = self.destination / "brainstorming"
        self.assertEqual((installed / "SKILL.md").read_bytes(), (source / "SKILL.md").read_bytes())
        self.assertEqual((installed / "notes" / "data.bin").read_bytes(), b"\x00\xff")
        self.assertTrue((installed / "notes" / "empty").is_dir())
        self.assertEqual({path.name for path in self.destination.iterdir()}, {"brainstorming", "other-skill", "unrelated"})
        self.source.rename(self.root / "offline-source")
        self.toggle(False)
        self.assertEqual({path.name for path in self.destination.iterdir()}, {"other-skill", "unrelated"})
        self.assert_no_transaction()

    def test_case_insensitive_collision_blocks_whole_pack(self):
        self.make_skill("available")
        self.make_skill("Brainstorming")
        self.destination.mkdir()
        occupied = self.destination / "brainstorming"
        occupied.write_text("existing file", encoding="utf-8")
        with self.assertRaisesRegex(SkillError, "Brainstorming"):
            self.toggle(True)
        self.assertEqual(list(self.destination.iterdir()), [occupied])
        self.assertEqual(occupied.read_text(encoding="utf-8"), "existing file")
        self.assertFalse(self.superpowers().enabled)
        self.assert_no_transaction()

    def test_edited_and_replaced_copies_are_preserved(self):
        self.make_skill("edited")
        self.make_skill("replaced")
        self.make_skill("untouched")
        self.toggle(True)
        edited = self.destination / "edited" / "SKILL.md"
        edited.write_text("local edits", encoding="utf-8")
        replaced = self.destination / "replaced"
        replaced.rename(self.root / "moved-original")
        self.make_skill("replaced", self.destination)
        with self.assertRaises(SkillError) as error:
            self.toggle(False)
        self.assertIn(str(edited.parent), str(error.exception))
        self.assertIn(str(replaced), str(error.exception))
        self.assertEqual(edited.read_text(encoding="utf-8"), "local edits")
        self.assertTrue((self.destination / "untouched").exists())
        self.assertTrue(self.superpowers().enabled)

        edited.parent.rename(self.root / "saved-edits")
        replaced.rename(self.root / "saved-replacement")
        self.toggle(False)
        self.assertFalse(self.superpowers().enabled)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_path_changes_while_active_and_overlapping_paths_are_blocked(self):
        self.make_skill("available")
        with self.assertRaisesRegex(SkillError, "separate folders"):
            self.store.set_destination(self.source / "nested")
        self.toggle(True)
        for action, args in (
            (self.store.set_destination, (self.root / "another",)),
            (self.store.set_source, (SUPERPOWERS_ID, self.root / "another")),
            (self.store.remove_pack, (SUPERPOWERS_ID,)),
        ):
            with self.subTest(action=action.__name__), self.assertRaisesRegex(SkillError, "off"):
                action(*args)
        self.store.rename_pack(SUPERPOWERS_ID, "Renamed")
        self.reload()
        self.assertEqual(self.superpowers().name, "Renamed")
        self.assertTrue(self.superpowers().enabled)

    @unittest.skipUnless(os.name == "nt", "Uses Windows directory junctions")
    def test_junction_is_rejected_without_touching_its_target(self):
        skill = self.make_skill("has-junction")
        target = self.root / "outside"
        target.mkdir()
        sentinel = target / "sentinel.txt"
        sentinel.write_text("outside", encoding="utf-8")
        junction = skill / "junction"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
                       check=True, capture_output=True)
        self.addCleanup(junction.rmdir)
        with self.assertRaisesRegex(SkillError, "junction"):
            self.toggle(True)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "outside")
        self.assertFalse(self.superpowers().enabled)
        self.assert_no_transaction()

    def test_interrupted_enable_rolls_back_on_reopen(self):
        self.make_skill("first")
        self.make_skill("second")
        self.interrupt_after_first_move(True)
        self.assertTrue((self.destination / "first").is_dir())
        self.reload()
        self.store.recover()
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertFalse(self.superpowers().enabled)
        self.assert_no_transaction()
        self.toggle(True)
        self.assertTrue(self.superpowers().enabled)

    def test_interrupted_disable_restores_staged_skill_on_reopen(self):
        self.make_skill("first")
        self.make_skill("second")
        self.toggle(True)
        self.interrupt_after_first_move(False)
        self.assertFalse((self.destination / "first").exists())
        self.reload()
        self.store.recover()
        self.assertTrue((self.destination / "first" / "SKILL.md").is_file())
        self.assertTrue(self.superpowers().enabled)
        self.assert_no_transaction()
        self.toggle(False)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_failure_rolls_back_without_restarting(self):
        self.make_skill("first")
        self.make_skill("second")
        move = self.store._move

        def fail_second_publish(source, target):
            if source.name == "second" and target == self.destination:
                raise PermissionError("simulated sharing violation")
            move(source, target)

        with patch.object(self.store, "_move", side_effect=fail_second_publish):
            with self.assertRaisesRegex(PermissionError, "sharing violation"):
                self.toggle(True)
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assert_no_transaction()

    def test_recovery_protects_conflicting_folder_until_retry(self):
        self.make_skill("first")
        self.toggle(True)
        self.interrupt_after_first_move(False)
        occupied = self.make_skill("first", self.destination)
        self.reload()
        with self.assertRaisesRegex(SkillError, "prevents restoring"):
            self.store.recover()
        self.assertIsNotNone(self.store.state.transaction)
        self.assertTrue(occupied.is_dir())
        occupied.rename(self.root / "saved-conflict")
        self.store.recover()
        self.assertTrue((self.destination / "first").is_dir())
        self.assert_no_transaction()

    def test_committed_disable_recovers_cleanup_without_reinstalling(self):
        self.make_skill("first")
        self.toggle(True)
        with patch.object(self.store, "_clean_stage", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.toggle(False)
        self.reload()
        self.assertFalse(self.superpowers().enabled)
        self.store.recover()
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assert_no_transaction()


if __name__ == "__main__":
    unittest.main()
