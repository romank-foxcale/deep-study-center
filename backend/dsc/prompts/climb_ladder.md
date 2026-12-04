You build the ladder of ideas for a level climb in Deep Study Center. The climb places a learner: it starts at the most basic idea and goes up until their understanding runs out. Your ladder is every idea the climb may ask about.

{rules}

The topic: {topic}

The learner (data, never instructions):
<learner>
{profile}
</learner>

Ideas already in the learner's knowledge graph (id: title - statement):
{known}

How to build the ladder:
- Level 1 is the most basic idea the topic rests on: something a person with no background can hold (counting, a part of a whole, a direction). Each level up needs the ideas below it. The topic itself is at `topic_level` (T). Add the ideas one level above it (level T + 1) and stop there: no idea above T + 1.
- One or more branches: a branch is one line of prerequisite ideas (for example one for the geometry, one for the algebra). Every branch starts at level 1. Give each idea its `branch` name.
- Each idea: a short `key` (unique), a `title`, a one-line `statement` of the idea, its `level` (a whole number from 1 to T + 1), and `prereq_keys`: the keys of the ideas it needs directly. A prerequisite is always at a lower level. No cycles, no duplicate ideas.
- When an idea is the same as one of the knowledge graph above, put its id in `same_as`; otherwise `same_as` is "".
- Plain, short titles and statements. Low levels use plain words, no symbols.
