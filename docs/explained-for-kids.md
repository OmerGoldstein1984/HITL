# Triage-HITL, explained for a 10-year-old

## The story

Imagine a big online shop. Every day, lots of customers write in: "Help, something is broken!"

Some messages are **emergencies**: "The whole website is down!" Others are **small**: "How do I change my password?"

A person can't read thousands of messages fast enough. So we built a **robot helper** that reads each message and puts it in the right box.

## The 4 boxes

| Box | How bad | Example | What happens |
|---|---|---|---|
| 🔴 **SEV1** | Everything is on fire | "The site is down!" | Call the engineer, even at night |
| 🟠 **SEV2** | Big problem | "Payments fail for some people." | Call the engineer |
| 🟡 **SEV3** | Normal problem | "The download is slow." | Fix it soon |
| 🟢 **SEV4** | Just a question | "How do I reset my password?" | Answer when there's time |

"SEV" is short for **severity**, which means "how bad".

## How the robot decides

```mermaid
flowchart TD
    A["📩 A message arrives"] --> B["📏 Rule check<br/>Scary words like 'down'?<br/>Then it is at least SEV1."]
    B --> C["🤖 The AI reads it<br/>and picks a box.<br/>It also says how sure it is."]
    C --> D["📏 Rule check again<br/>Fixes the AI if it broke a rule."]
    D --> E{"Is the robot sure?"}
    E -->|"Not sure"| F["🧑 A person checks it"]
    E -->|"Sure, and it's 🔴 or 🟠"| G["🚨 Call the engineer"]
    E -->|"Sure, and it's 🟡 or 🟢"| H["📥 Put it in the normal list"]
```

1. **Rules first.** Rules are like school rules: they never change their mind. If a message says "down", it goes to 🔴, even if the AI thinks it's small.
2. **The AI guesses.** The AI is a computer brain that reads words. It picks a box, and says how sure it is, from 0 (no idea) to 1 (totally sure).
3. **Rules again.** They fix any guess that breaks a rule.
4. **Not sure? Ask a person.** If the AI is less than 70% sure (80% for 🔴), a person checks it on a web page. This is called **HITL**: **H**uman **I**n **T**he **L**oop. It means "a person stays in charge".
5. **Big important customers** with a 🔴 always get a person to check first.

The robot **never** wakes an engineer at night if it isn't sure. Waking people up for nothing is bad!

## How the robot gets smarter

It's like school:

- **Homework:** every time a person fixes the robot's answer, the right answer is saved.
- **Test:** we give the robot 150 messages where we already know the right box. We count how many it gets right. The goal is 85 out of 100.
- **Most important:** catch the 🔴 emergencies. The goal is to catch 95 out of every 100.
- **Three robot judges** also grade the answers, like three teachers. We check if the teachers agree with each other.
- **New ideas:** the robot can suggest a new rule. We test it. It's kept only if the score goes up, **and** a person says "yes".

## The parts

| Part | What it is, like... |
|---|---|
| **The app** | The robot's body. A Python program. |
| **The AI (NVIDIA)** | The robot's brain. It lives on the internet. |
| **The database** | The robot's notebook. It remembers every message. |
| **Langfuse** | A video camera. It records every step, so we can see *why* the robot chose a box. |
| **The review page** | The person's desk. Unsure messages pop up there by themselves. |
| **GitHub** | The robot's school. It tests every change before it goes live. |
| **Docker** | A lunchbox. It packs the app so it works the same on every computer. |

## Words you might hear

| Word | Means |
|---|---|
| Ticket | One customer message |
| Triage | Sorting by how urgent, like a nurse in a hospital waiting room |
| Prompt | The instructions we write for the AI |
| Confidence | How sure the AI is, from 0 to 1 |
| Page | Calling the engineer on duty |
| Eval | A test for the AI |
| Accuracy | How often the AI is right |
| Recall | Out of the real emergencies, how many we caught |
| Secret | A password or key. It never goes in the code. |

## One rule to remember

**The robot helps. A person decides when it matters.**

---

Ready for more? Go to the [docs list](README.md).
