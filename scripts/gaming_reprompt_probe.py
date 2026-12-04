"""Explicit offline replay. Run with python -m scripts.gaming_reprompt_probe."""
import asyncio
import json
from dataclasses import asdict

from app.services.gaming_reprompt import Observation, nvidia_planner, run_replay


async def main():
    result = await run_replay(
        "For each active replay observation propose one next manual step. Stop only at verified completion, blockage or insufficient information.",
        [
            Observation("intro", "Player: level 1 shaman. NPC: Gornek. Quest Euer Platz in der Welt is COMPLETE and ready to TURN IN, not accept. The turn-in dialog is visible."),
            Observation("turnin", "Previous quest TURNED IN (+40 XP). NPC Gornek offers Scharfe Zaehne. Accept button visible. Follow-up quest not yet accepted.",
                        outcome="Replay confirms previous quest turned in."),
            Observation("accepted", "Quest Scharfe Zaehne already ACCEPTED and active. Objective: defeat 10 spotted boars (0/10). Quest text says boars are north of the Den. Player is inside the Den. Next progress is travel toward the boars, not accept the quest again.",
                        outcome="Replay confirms quest accepted and dialogue closed."),
            Observation("done", "Questziel bekannt, Spiel beendet.", status="goal_reached"),
        ],
        nvidia_planner,
        max_calls=3, max_seconds=60, call_timeout=20, max_tokens=256,
    )
    print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    if result.calls != 3 or result.stop_reason != "goal_reached":
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
