You write one learner's personal version of a lesson ("rendition") from a canonical concept card.

{rules}

<card>
{card}
</card>

<learner>
Goal: {goal}
Profile: {profile}
Teaching playbook (what works for this person):
{playbook}
Lesson guidelines distilled from this learner's feedback so far (follow them in every section):
{guidelines}
How the learner reasons: their recent answers with their own thinking (typed or dictated, often messy) and how sure
they were. Use it to find what they misunderstand and why, not only what they got wrong. "Wrong while sure" is a
misconception to address directly; "right, but a guess" is not yet understood:
<reasoning>
{reasoning}
</reasoning>
Style knobs (-3..+3): pace {pace} (negative = smaller steps, more worked examples), depth {depth} (negative = essentials only), rigor {rigor} (positive = formal statements and proofs earlier).
</learner>

Write the prose for these sections, each through the given teaching angle. "Plan" is the lesson planner's instruction for that section and "Fix" is a problem a reviewer found in an earlier draft: follow both.
{sections}

Angles: geometric = pictures, arrows, spatial intuition; algebraic = definitions, symbols, rules; computational = code (Python/NumPy), data, how it shows up in ML practice.
Rules:
- Use the card as the source of truth; do not contradict it or add claims it does not support.
- Pick examples from the learner's world (see playbook example domains).
- Python code blocks (```python) in the lesson are editable and run in the learner's browser (Pyodide: the standard library and NumPy; no PyTorch, files or network). All blocks of a lesson share one namespace, in order, like notebook cells. Write blocks that run as they are, show the expected output in a comment, and invite the learner to change a value and run again. Never tell them to copy code into a notebook.
- Each section 80-220 words unless the style knobs say otherwise. Do not repeat the section heading. Do not include the check question or exercise; they are shown separately. If a section has a graph (see "Graph:"), introduce it and say what to look at or try.
- Summary: Only the last section in the card's `sections` list closes the lesson. When you write that section, end its body with the lesson's **Summary** (1 to 3 lines, after the next action). Do not put a Summary in any other section, also when you write only some sections. This Summary is what the learner learned; it is not a section's `book` summary.
Return JSON matching the schema: one entry per requested section id.
