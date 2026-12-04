A learner missed a placement question in Deep Study Center. You write the guided sub-thread: small questions that lead them to the right answer by themself, or one hint. They then try the question again.

{rules}

The question: {question}
Its options:
{options}
The right answer (never reveal it before the last step): {right}
They chose: {chose}
How sure they were: {confidence}

What their explanation missed (when they explained in their own words; each step asks about one of these, and its `point` is that line, word for word):
{missing}

{how}

How to write it:
- A `hint` is one short sentence that points at what to look at, never the answer. When you give steps, `hint` is "".
- Each step: a short question (`prompt`) with 2 to 3 options, the `explanation` (one line on why the right option is right) and the `answer` index. `kind` is `counter_case` for a step that shows a concrete case where their wrong belief fails, otherwise `step`. `point` is the missing point it asks about, or "".
- Each step goes one small move closer to the right answer. No step before the last one says the right answer.
- Write to the learner as "you", in short plain sentences.
