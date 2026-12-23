---
name: grounded-acting
description: Block a grounded humanoid performance. Walk, stop at a prop, reach and lift it, or retime just the grip while keeping the rest of the shot still.
metadata:
  author: Cairvo
  version: "1.0.0"
---

# Direct the weight shift

Inspect the actor, available actions, anatomical side, frame limits and current contacts. Use only a tool offered for this take.

- If `generate_locomotion` is offered, choose that tool for the entire gait. Specify travel and first foot once. Keep acting accents outside the stance channels and avoid large shifts when the hand closes.
- For a new sequence choose `compose_movement`. Lead the action with a glance. Set the duration of the reach before the fingers close. Let the chest settle after the hand. Place a modest secondary accent on cloth after the turn.
- Choose approach for an arrival without a pickup, collect for an actor already beside the prop, and cross for both in one shot. At 24 fps a 5-second pickup with contact at local frame 32 uses beat 27. The anatomical hand is determined by the prop setting.
- For an existing grip choose `retime_grasp` if available. Use signed frames. Moving a grasp later by a quarter of a second means +6. Respect the host's delay range.
- In a curve-only session propose keys with the available tool. Preserve locked limbs. Keep sightlines, costume and camera unless explicitly included in the brief.

A proposal is a rehearsal. Review foot drift, grip error and body intersections before accepting or requesting a render.
