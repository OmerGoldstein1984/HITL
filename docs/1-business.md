# 1. The business

## The problem

A software company sells an app to other companies (this is called **B2B SaaS**: business-to-business software as a service).

Customers write in when something breaks. Each message is a **ticket**. Hundreds arrive every day.

Someone must read each ticket and decide:

1. **How bad is it?** (severity)
2. **What kind of problem is it?** (category)
3. **Which team should fix it?** (team)

This sorting is called **triage**, like a nurse in a hospital waiting room deciding who goes first.

## Why it matters (money)

| Mistake | What happens | Cost |
|---|---|---|
| Real emergency filed as small | Site stays down, nobody knows | Customers leave. Big customers may get money back by contract (an **SLA**, a promise of uptime). |
| Small thing filed as emergency | An engineer is woken up at 3 a.m. for nothing | Tired engineers, they start ignoring alarms. |
| Slow sorting | People wait | Unhappy customers. |

So the two most important things are:

- **Catch every emergency.** Missing one is the worst mistake.
- **Don't cry wolf.** Waking people up for nothing is the second worst.

## The 4 levels

| Level | Simple | Real definition (from the AI's instructions) | What happens |
|---|---|---|---|
| **SEV1** | On fire | Outage or data loss for many users | Page (call) the on-call engineer now |
| **SEV2** | Big problem | Core feature badly broken, no workaround; or one enterprise customer blocked | Page the on-call engineer |
| **SEV3** | Normal bug | Limited impact or a workaround exists | Fix in normal work |
| **SEV4** | Noise | Question, how-to, feature request, spam | Answer when there's time |

## Customer tiers

| Tier | Simple | Why it matters here |
|---|---|---|
| `free` | Doesn't pay | Normal handling |
| `pro` | Pays | Normal handling |
| `enterprise` | Big contract | Never below SEV3. An enterprise SEV1 always gets a person to confirm before paging. |

## Teams

`platform` (servers, API errors, speed), `payments` (billing), `identity` (login, passwords), `data` (exports, reports), `security` (breaches, legal), `support` (questions, everything else).

## Who uses the app

| Person | What they do with it |
|---|---|
| **On-call engineer** | Gets paged for real SEV1/SEV2 tickets. |
| **Support reviewer** | Opens `/review`, checks tickets the AI was unsure about, accepts or corrects them. |
| **AI engineer (you)** | Runs tests (evals), reads the scores, approves improvements, changes rules. |
| **Manager** | Looks at the scores: is the AI good enough to trust? |

## What "good" means (the goals)

| Goal | Simple | Number |
|---|---|---|
| Severity accuracy | Right level most of the time | 85% or more |
| SEV1 recall | Catch the emergencies | 95% or more |
| SEV4 precision | "Just noise" really is noise | 90% or more |
| HITL rate | Not too many sent to people | 25% or less |

Why HITL rate has a limit: if the AI sends everything to a person, it saves no work.

## Say it in an interview

> "It's an AI triage system for support tickets. It sorts each ticket by severity, category and team, pages on-call only for confident SEV1/SEV2, and sends uncertain cases to a human. The design goal is: never miss an outage, never wake someone up for a guess."
