# Security policy

WaterBot is a research chatbot run by our Arizona State University research group. We take reports of security problems seriously.

## Reporting a vulnerability

**Please do not report security problems in public GitHub issues.** Instead, use GitHub's **"Report a vulnerability"** button on the repository's **Security** tab. Only the maintainers can see these reports.

Please include what you found, the steps to reproduce it, and what an attacker could do with it. We aim to:
1. acknowledge your report within **5 working days**, and
2. tell you how we plan to fix it within **30 days**.

## Rules for testing

- Test only against your own local copy (see the README for running WaterBot locally), **not** the live site at azwaterbot.org.
- Do not access, change or delete other people's data.
- Do not run denial-of-service or high-volume automated attacks.
- Give us reasonable time to fix a problem before you disclose it.

## Scope

**In scope:** the WaterBot application in this repository (FastAPI backend, React frontend, chat safety checks).

**Out of scope:** third-party services we use (OpenAI, Railway, Cloudflare, Google Analytics), and social-engineering of our team.

## How we test

WaterBot was tested against the OWASP AI Testing Guide (see the Security section of the README). We repeat security testing after major changes.
