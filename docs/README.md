# Docs: read in this order

Every doc uses the same pattern for each idea:

- **Simple:** what it is, in kid words.
- **Real:** what an engineer means.
- **In our code:** the file to open.
- **Say it in an interview:** one sentence you can use.

| # | Doc | You learn | Time |
|---|---|---|---|
| 0 | [explained-for-kids.md](explained-for-kids.md) | The whole thing as a story | 5 min |
| 1 | [1-business.md](1-business.md) | Who pays, why it matters, what "good" means | 5 min |
| 2 | [2-ai-words.md](2-ai-words.md) | Every AI word, simple then real | 10 min |
| 3 | [3-llm.md](3-llm.md) | How the app talks to the AI, and what happens when it fails | 10 min |
| 4 | [4-hitl.md](4-hitl.md) | When a person must check, and when an engineer gets called | 10 min |
| 5 | [5-evals-and-judges.md](5-evals-and-judges.md) | How we test the AI, and how AI judges grade it | 10 min |
| 6 | [6-improver.md](6-improver.md) | How the app suggests its own fixes, safely | 10 min |
| 7 | [7-code-map.md](7-code-map.md) | Which file does what, and what to read first | 10 min |
| 8 | [8-daily-work.md](8-daily-work.md) | Recipes: run it, change a rule, fix a problem | 10 min |
| 9 | [9-interview.md](9-interview.md) | 30 questions with short answers | 15 min |
| 10 | [10-defend-the-code.md](10-defend-the-code.md) | Each main function: why this way, what else, what if it fails, the test that proves it, hard questions. Plus the architecture trade-offs | 25 min |

**The 5 big ideas** (if you remember nothing else):

1. **LLM:** an AI reads each ticket and picks how bad it is.
2. **Rules sandwich:** fixed rules run before and after the AI, so the AI can't break safety rules.
3. **HITL:** when the AI is unsure, a person decides. Nobody gets woken up by an unsure guess.
4. **Eval + LLM-as-a-judge:** we test the AI on 150 tickets with known answers, and 3 AI judges grade it too.
5. **Improver:** the app suggests better rules or instructions, tests them, and a person approves.
