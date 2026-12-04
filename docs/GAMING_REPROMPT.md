# Gaming reprompt: bounded planning replay

2026-12-04. The first run verified game capture, scoped input, native follow,
quest acceptance and turn-in. The live game is intentionally not controlled by
this component.

- Default planner: NVIDIA Nemotron 3.5 Lightning 30B-A3B via existing provider.
- Optional reviewer: Nemotron 3 Ultra 550B-A55B, explicitly enabled, once per run; replay-mode reviewer has not yet been live qualified.
- Each fresh observation yields a new prompt with immutable system instructions,
  the goal, the previous proposal, and the externally observed outcome.
- Compact calls disable thinking and request a strict JSON schema. The same schema is validated locally; incomplete output is rejected. Proposals remain advice, not executable commands.
- Terminal states, repeated observation keys, bad output, timeout, provider
  failure and call/time limits stop the run. No automatic retry or fallback.
- Observer keys must describe actual semantic state, not incrementing frame IDs.
- The module has no game input, process control, live polling, or background task.
  No API/MCP permissions, production services or credentials are changed. The provider adapter preserves existing behavior unless compact mode is explicitly selected.

## Verify

From the repository root with the TriForce interpreter:

```sh
python -m unittest discover -s tests -p test_gaming_reprompt.py
python -m scripts.gaming_reprompt_probe
```

The second command makes at most three explicit NVIDIA calls using the existing
configured account. Free endpoint metadata is not a billing guarantee.

## Measured replay (2026-12-04)

Initial thinking-enabled requests exhausted the entire 512-token completion
budget without visible content. Plain JSON mode also produced incorrect quest
phases and an extra field. The compact schema and clearer observed state yielded
three valid successive proposals, each taking 960 / 820 / 790 ms, with 465 /
509 / 553 total tokens (1,527 summed, including input), followed by a verified
terminal observation. Turn-in and follow-up acceptance suggestions were correct;
the third suggested northward travel but also introduced an unsupported
northwest direction and an incorrect description of the boars. Semantic
grounding is therefore not qualified, and schema validation alone is not
sufficient to authorize game input.

References:
- https://docs.nvidia.com/nim/large-language-models/2.0.10/get-started/advanced/get-started-nemotron-3.5-lightning
- https://build.nvidia.com/nvidia/nemotron-3.5-lightning-30b-a3b/apireference

Next: qualify a read-only observation source and benchmark local vision and
small planning models. For a live run use explicit operator authorization,
check the game server rules, require owner-bound access and retain a manual
stop. The replay is not proof of autonomous gameplay or permanent ChatGPT
session continuity.
