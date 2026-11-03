# Phase 21 summary — launch readiness

Branch `phase/21-launch-readiness` (from `phase/20b-quiz-from-notes`) · 2026-10-04 · technical detail in [`PHASE_21_REPORT.md`](PHASE_21_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 21. Most of this phase is not code, so this page separates what is finished from what only you can do. The full list is [`../LAUNCH_CHECKLIST.md`](../LAUNCH_CHECKLIST.md).

## What is finished

- **The server refuses to start unsafely.** In staging and production it will not run without real https website addresses, a correct proxy count, an antivirus scanner that must answer before a PDF is accepted, a password on the metrics page, and Razorpay keys set together (and live, not test, keys in production). Each rule came from asking "what would run but be wrong?"
- **Every route has a rate limit.** A review found 19 student write routes and 39 read routes that had no limit of their own. Now every route is under a floor of 240 requests a minute per signed-in session and 1,200 per network address, on top of the stricter limits some routes already had. The payment webhook is exempt, since Razorpay signs it.
- **Permissions tried on every route.** A test now sends real requests to about 260 routes: with no sign-in each must say 401, a student must be refused on every admin route, and a content editor on every administrator-only route. It found nothing wrong, which is the point of having it.
- **Two leaks closed.** The metrics page was open to anyone on the public port; it now needs a token. A server crash on a file link wrote the signed link into the log; it now writes the route name.
- **Dependencies checked.** The Python packages have no known vulnerabilities. Both web apps were on a Next.js version with critical advisories (the flaws are in the Next server, which a static site does not run, but it is patched anyway): both are now on 16.3.8. The website has four high advisories left through the push library's database part, which the site never loads.
- **A backup was restored, and it matched.** The drill dumped the local database, restored it into a scratch database and found all 83 tables and 8,031 rows identical, with the same migration version and extensions, in about ten seconds. The script is in `scripts/` and works on any PostgreSQL in a container.
- **A runbook and a launch checklist** for whoever is on call and for you.
- **A load-test script** for the busiest student pages, ready to point at staging.
- **A design for video at scale** (ADR 007): nothing built.

## What only you can do

1. **Razorpay.** Valid test keys, then one real purchase and one real refund; later the live keys and the webhook secret. Today no purchase or refund has ever run against the real gateway (the test key is refused).
2. **Keys.** Rotate the Firebase key that was pasted into a chat; create the web-push (VAPID) key.
3. **AWS staging** that mirrors production, with a ClamAV antivirus server next to the API. Most of the rows in the checklist are waiting for it.
4. **Legal and language.** A lawyer on `/terms` and `/privacy`; a native Hindi speaker on every Hindi string; one real Hindi compilation PDF through the extraction screen.
5. **Answer the video questions** in ADR 007 (how many hours, DRM or not, offline or not, and whether to launch with one MP4 on S3 behind a CDN).
6. **Decide the open product questions** listed at the end of the checklist (who writes current affairs, tutor quota numbers, retention).

## Not good yet

- **The website is slow on a phone.** The first real Lighthouse run (possible now that Chromium launches) scored performance 45 to 66 out of 100 with the largest content taking 6 to 21 seconds. The home page moves 3.5 MB; 1.2 MB of it is the animation player. Accessibility and search scores are good. This needs frontend work before launch; no performance target was ever agreed, so agree one.
- **Two accessibility checks fail** on the website's dates and study-plan pages (a green badge's contrast), exactly as before the Next.js update.
- **Most screens still run on sample data.** The backend for current affairs, the daily quiz, announcements, the inbox, streaks, the tutor, quiz from notes and the staff screens now exists; the websites still need their sample-data switches turned off one by one.
- **A real penetration test** has not been done and nothing above replaces one.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | My first check for missing rate limits looked for a function call in each handler and so listed routes that limit through a dependency instead. | I stopped trusting the list and added one limit above every route, with a test that fails if a route is mounted outside it. |
| 2 | Adding startup rules broke the existing tests that build a "production" configuration. | One shared, fully safe configuration in the test setup; each test changes the one thing it is about. |
| 3 | The route-list test could not see a limit that belongs to the router rather than to each route. | The test checks the router's own dependency list and that nothing is mounted outside that router. |
| 4 | The restore script wrote its dump to a path Git Bash on Windows rewrote before docker saw it. | The script turns that rewriting off. |
| 5 | Lighthouse could not start Chrome ("spawn UNKNOWN"), as noted in earlier phases. | The full Chrome will not run on this machine, but Playwright's headless shell does; I started that with a debugging port and pointed Lighthouse at it. |
| 6 | Tests that make many requests from one address would hit the new address limit. | The test configuration switches the floor off; its own tests turn it on. |
