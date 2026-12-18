"""A combatant who starts a fight hurt keeps its maximum HP.

`combat.py init` set every combatant's max_hp to its current hp, so anyone
who entered a fight wounded (a character, or a creature hit before
initiative was rolled) showed on the tracker as full: 5/5 instead of 5/12.
"""
import json
import pathlib
import subprocess
import sys
import unittest

COMBAT = pathlib.Path(__file__).resolve().parent.parent / "skills" / "dnd" / "scripts" / "combat.py"


def _init(combatants: list) -> tuple[str, dict]:
    r = subprocess.run([sys.executable, str(COMBAT), "init", json.dumps(combatants)],
                       capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0, r.stderr
    state = json.loads(r.stdout.split("STATE_JSON: ", 1)[1].splitlines()[0])
    return r.stdout, {c["name"]: c for c in state}


class InitMaxHpTest(unittest.TestCase):
    def test_a_hurt_combatant_keeps_its_maximum(self):
        out, state = _init([
            {"name": "Flerb", "dex_mod": 0, "hp": 5, "max_hp": 12, "ac": 16, "type": "pc"},
            {"name": "Goblin", "dex_mod": 1, "hp": 7, "ac": 15, "type": "npc"},
        ])
        self.assertIn("5/12", out)
        self.assertEqual((state["Flerb"]["hp"], state["Flerb"]["max_hp"]), (5, 12))

    def test_without_max_hp_the_current_hp_is_the_maximum(self):
        _, state = _init([{"name": "Goblin", "dex_mod": 1, "hp": 7, "ac": 15, "type": "npc"}])
        self.assertEqual(state["Goblin"]["max_hp"], 7)


if __name__ == "__main__":
    unittest.main()
