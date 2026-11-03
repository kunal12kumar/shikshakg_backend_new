# Frontend guide: exam dates, study plans and web push notifications

For the web team (Next.js). Backend phases 11 to 14 are done; push was verified against real Firebase from a Chrome browser. This guide is everything the website needs to show exam dates, receive push notifications, and use the official exam date in study plans (section 9). Mobile app notes are in section 8.

Base URL: `/api/v1`. All requests below need `Authorization: Bearer <access token>` (the same token the site already uses). Errors always look like:

```json
{ "error": { "code": "invalid_push_token", "message": "…", "details": null, "request_id": "…" } }
```

A `429` has a `Retry-After` header (seconds). A `401` means refresh the token as the site already does.

---

## 1. What the student gets

1. **Exam dates list** for the exam they follow (application opens/closes, admit card, exam date, answer key, result), each with an official link and "last checked" date.
2. **Optional push notifications**, only if they turn them on:
   - when staff publish a new date or correct one ("New date: SSC CGL", "Date changed: SSC CGL", "Cancelled: SSC CGL");
   - a reminder **7 days** and **1 day** before an application deadline, admit card date or exam date, at 08:00 IST.
3. Limits that protect them: at most **3 notifications a day**, none between **21:00 and 07:00** in their time zone (they wait until morning instead), no personal data in the text. The language follows their profile language (English or Hindi).

Nothing is sent until the student opts in. Opt-in is off by default.

---

## 2. Showing the exam dates

`GET /exams/{exam_slug}/events` (signed in)

Query (all optional): `from=YYYY-MM-DD` (default: today in India; use an earlier date to show past events), `kind=` repeatable (`notification`, `application_open`, `application_close`, `admit_card`, `exam_date`, `answer_key`, `result`), `stage=` a stage slug such as `tier-2` (that stage plus the dates about the whole exam), `limit` (1 to 100, default 100).

`stage_slug` says which stage of the exam a date is for (`tier-1`, `tier-2`…); `null` means the whole exam. Show the stage next to the date, and for a student who chose a stage in their goal, pass `stage=<their stage>` so they only see their own dates.

```json
{
  "exam_slug": "ssc-cgl",
  "as_of": "2026-10-03",
  "notice": "Dates come from the official source linked on each item. Check it before you act.",
  "events": [
    {
      "id": "01a1…",
      "kind": "exam_date",
      "title": "Tier 1 examination",
      "stage_slug": "tier-1",
      "starts_on": "2026-12-09",
      "ends_on": null,
      "certainty": "tentative",
      "source_url": "https://ssc.gov.in/…",
      "source_checked_at": "2026-10-02T10:15:00Z",
      "days_until": 67
    }
  ]
}
```

Display rules (please follow them; wrong dates cost students a year):

- Always show the **source link** and the **"checked on"** date, and show the `notice`.
- `certainty: "tentative"` must read as tentative ("expected"). `"cancelled"` must read as cancelled, not hidden.
- `starts_on` / `ends_on` are **calendar dates in India**, not instants. Format them as dates; do not convert them through the browser time zone.
- `days_until` is negative once the event has started. For an application window, `ends_on` is the deadline.
- Events that have ended are already left out of the default list.
- Cache for up to 60 seconds (the response says `Cache-Control: private, max-age=60`).

Other errors: `404 exam_not_found`.

---

## 3. Turning on push: the flow

Do not ask for permission when the page loads. Ask when the student clicks something like "Notify me about exam dates".

```
click "Notify me"
   └─ Notification.requestPermission()           // browser prompt
        ├─ "denied"  → explain how to re-enable in browser settings; stop
        └─ "granted" → register service worker
             └─ getToken()                       // Firebase gives a device token
                  └─ POST /notifications/devices            // tell our backend
                       └─ PUT /notifications/preferences/exam_events {enabled:true}
```

On every sign-in (and whenever the token changes), call `POST /notifications/devices` again. It is safe to repeat: it refreshes the device. On sign-out, call `DELETE /notifications/devices/{id}`.

### 3.1 One-time setup

1. Use the existing Firebase project **shikshakg-404ab** and its **Web app** (already created). The web config is public and can live in the frontend:

   ```js
   const firebaseConfig = {
     apiKey: "AIzaSyDPK3vRFE5jVeWSGMQYxkyvvKHmKRTm91c",
     authDomain: "shikshakg-404ab.firebaseapp.com",
     projectId: "shikshakg-404ab",
     storageBucket: "shikshakg-404ab.firebasestorage.app",
     messagingSenderId: "664905422822",
     appId: "1:664905422822:web:4c886326181a6d93936827",
   };
   ```

2. **Web push key (VAPID).** In the Firebase console: Project settings → Cloud Messaging → Web configuration → Web Push certificates → **Generate key pair**. Put the public key in an environment variable, for example `NEXT_PUBLIC_FIREBASE_VAPID_KEY`. (The Phase 12 test page worked without it, but set it for production so tokens are tied to your site.)

3. Ask the backend owner to add the site origin to `CORS_ORIGINS` for each environment (for example `http://localhost:3000`, and the production domain).

4. **HTTPS is required** in production. `localhost` is allowed for development.

### 3.2 The service worker

It must be served from the **site root**, with exactly this file name: `public/firebase-messaging-sw.js`.

```js
// public/firebase-messaging-sw.js
importScripts("https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js");
importScripts("https://www.gstatic.com/firebasejs/10.12.2/firebase-messaging-compat.js");

firebase.initializeApp({ /* the firebaseConfig above */ });
firebase.messaging(); // shows notifications that arrive while no tab is in front

// Optional: open the right page when the student clicks the notification.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const fcm = event.notification.data && event.notification.data.FCM_MSG;
  const data = (fcm && fcm.data) || {};
  // data.type === "exam_event"; data.exam_slug; data.event_id; data.variant
  const path = data.exam_slug ? `/exams/${data.exam_slug}/dates` : "/"; // use your real route
  event.waitUntil(clients.openWindow(path));
});
```

The exact place the click data sits (`FCM_MSG`) comes from the Firebase SDK; check it in the browser once with the test page before relying on it. If you keep the SDK's default click behaviour, a click simply opens the site.

Keep the Firebase SDK version in the worker the same as the one the app uses.

### 3.3 Getting the token and registering it (client)

```ts
import { initializeApp } from "firebase/app";
import { getMessaging, getToken, onMessage } from "firebase/messaging";

const app = initializeApp(firebaseConfig);

export async function enablePush(api: (path: string, init?: RequestInit) => Promise<Response>) {
  if (!("Notification" in window) || !("serviceWorker" in navigator)) {
    return { ok: false, reason: "unsupported" } as const;
  }
  const permission = await Notification.requestPermission();
  if (permission !== "granted") return { ok: false, reason: permission } as const;

  const registration = await navigator.serviceWorker.register("/firebase-messaging-sw.js");
  await navigator.serviceWorker.ready;

  const token = await getToken(getMessaging(app), {
    vapidKey: process.env.NEXT_PUBLIC_FIREBASE_VAPID_KEY,
    serviceWorkerRegistration: registration,
  });

  const device = await api("/notifications/devices", {
    method: "POST",
    body: JSON.stringify({ token, platform: "web", app_version: "web-1" }),
  }).then((r) => r.json());
  localStorage.setItem("push_device_id", device.id);

  await api("/notifications/preferences/exam_events", {
    method: "PUT",
    body: JSON.stringify({ enabled: true }),
  });
  return { ok: true, deviceId: device.id } as const;
}

// Messages that arrive while the site is open in front are NOT shown by the browser.
// Show your own toast/banner here.
onMessage(getMessaging(app), (payload) => {
  // payload.notification.title / .body ; payload.data.exam_slug / .event_id
});
```

Use the site's existing API helper so the `Authorization` header and refresh-on-401 logic apply.

### 3.4 Sign-out and turning off

- **Sign out:** `DELETE /notifications/devices/{id}` using the id saved at registration (`204`). Do this before clearing the access token.
- **Turn the alerts off but keep signed in:** `PUT /notifications/preferences/exam_events` with `{"enabled": false}`.
- If the student blocks notifications in the browser later, nothing breaks; the backend finds out when Firebase rejects the token and stops using that device.

---

## 4. Endpoint reference

All are rate limited (reads 60 per minute, writes 20 per minute, per student). The notification endpoints (except the delete) return `Cache-Control: private, no-store`.

### `GET /notifications/preferences`

```json
{
  "categories": [{ "category": "exam_events", "enabled": false }],
  "quiet_hours_start": 21,
  "quiet_hours_end": 7,
  "timezone": "Asia/Kolkata",
  "daily_limit": 3,
  "has_active_device": true
}
```

Use it to draw the settings screen: the toggle, the quiet hours and limit as read-only text, and a hint ("add this browser") when `has_active_device` is false. A category is `enabled: false` until the student turns it on.

### `PUT /notifications/preferences/{category}`

Body `{ "enabled": true }`. Currently the only category is `exam_events`. Returns the same shape as `GET`. An unknown category is `422`.

### `POST /notifications/devices`

Body:

```json
{ "token": "<FCM token>", "platform": "web", "app_version": "optional, up to 40 characters" }
```

`platform` is `web`, `android` or `ios`. Returns `200` with `{ id, platform, app_version, registered_at, last_seen_at }`.

- Repeating it with the same token refreshes the device (same `id`).
- A token belongs to one student: if someone else signs in on the same browser and registers, the token moves to them.
- A student keeps at most **10** devices; the least recently used are switched off.
- `400 invalid_push_token`: the token is not in a valid format (16 to 4096 characters from letters, digits and `_ - : . = %`). Real FCM tokens always pass.

### `GET /notifications/devices`

List of the student's active devices (same fields).

### `DELETE /notifications/devices/{id}`

`204`. Someone else's or unknown id is `404 device_not_found`.

---

## 5. What a notification looks like

```json
{
  "notification": { "title": "New date: SSC CGL", "body": "Tier 1 examination: 9 Dec 2026 (tentative)" },
  "data": { "type": "exam_event", "exam_slug": "ssc-cgl", "event_id": "01a1…", "variant": "new" }
}
```

`variant` is one of `new`, `changed`, `t7` (7 days to go), `t1` (tomorrow), `plan` (their study plan was rebuilt because the exam date moved; the title is "Study plan updated: …", and `event_id` is the new date). Open the study plan screen for `plan`. Use `exam_slug` and `event_id` to open the right screen. The page you open must require sign-in as usual; never rely on the notification as proof of anything.

---

## 6. Testing

- A working reference is `tools/push-test/` in the backend repo: run `python -m http.server 5500` inside it, open `http://localhost:5500/index.html`, allow notifications, copy the token.
- With the backend running locally (`docker compose up`), register the token through the API and have an admin publish a date: the notification arrives in under a minute (the sender runs every minute). Reminders only fire at 08:00 IST.
- Check three states: tab in front (your `onMessage` runs, no system pop-up), tab in the background (system pop-up from the service worker), browser closed (pop-up still appears if the browser process is running).
- Test the denied path: block notifications for the site and make sure the UI explains how to re-enable.

## 7. Known limits (be honest with users)

- Delivery depends on the browser and operating system; Safari/iOS web push needs the site installed to the Home Screen and extra setup. Not tested.
- A notification may arrive up to about a minute after a date is published, and reminders only at 08:00 IST.
- A date for one stage is only sent to students aiming at that stage (and to students who chose no stage). A date for the whole exam goes to everyone who follows the exam.
- Quiet hours and the daily limit are fixed for now (21:00 to 07:00, 3 a day); the student cannot change them yet.
- The Hindi wording has not been reviewed by a Hindi speaker.
- Only Chrome on Windows has been tested.

## 8. Mobile app later

The same endpoints work: register with `platform: "android"` or `"ios"` and the token from the Firebase SDK for that platform. iOS also needs an Apple push key uploaded in Firebase. No backend change is needed.


---

## 9. Study plans and the official exam date

A student no longer has to type the exam date. The backend can take it from the exam's published exam dates, using **the stage in the student's goal** (the stage they picked when they added the exam; see the exam-goals endpoints).

### 9.1 Preview the date a plan would use

`GET /study-plans/exam-date?exam_slug=ssc-cgl` (signed in)

```json
{
  "exam_slug": "ssc-cgl",
  "exam_stage_slug": "tier-1",
  "official": {
    "event_id": "01a1…",
    "title": "Tier 1 examination",
    "exam_date": "2026-12-09",
    "certainty": "tentative",
    "source_url": "https://ssc.gov.in/…",
    "source_checked_at": "2026-10-02T10:15:00Z"
  },
  "note": "…"
}
```

`official` is `null` when no date is published for the student's stage (or for the whole exam). Rules: a date for the student's own stage beats a date for the whole exam; dates for other stages are never used; a student with no stage in their goal gets the soonest upcoming date. Use this to prefill the plan form ("Your exam: 9 Dec 2026, tentative. Source: …") and let the student change it.

### 9.2 Create a plan

`POST /study-plans` with an `Idempotency-Key` header (as before). `exam_date` is now **optional**:

```json
{ "exam_slug": "ssc-cgl", "daily_minutes": 90 }
```

- Omit `exam_date` to use the official date. If there is none: `400 exam_date_required` (show the date picker).
- Send `exam_date` and it is always used.
- `400 invalid_exam_date`: the date must be after today and within 730 days.
- A retry with the same Idempotency-Key returns the original plan (`200`, `reused: true`) even if the official date changed in between.

### 9.3 New fields on every plan (create, `GET /study-plans/current`, `GET /study-plans/{id}`)

| Field | Meaning |
|---|---|
| `exam_date_source` | `"official"` (taken from the exam dates) or `"request"` (the student sent it) |
| `exam_date_certainty` | for an official date: `tentative` or `confirmed` when the plan was made; `null` otherwise. Show "tentative" to the student. |
| `official_exam_date` | the exam's official date for the student's stage **right now** (same shape as `official` above), or `null` |
| `official_date_differs` | `true` when `official_exam_date` is not the date this plan was built for |
| `exam_stage_slug` | the stage from the student's goal that the official date was picked for, or `null` |
| `rebuilt` | `null`, or `{ replaces_plan_id, reason: "official_date_changed", previous_exam_date }` when the system rebuilt this plan for them |

### 9.4 Plans rebuild themselves

When an admin publishes a corrected exam date, the backend (within about a minute) rebuilds every **active plan that was built from the official date** and whose date changed for the student's stage:

- the new plan starts today and keeps the student's `daily_minutes`;
- ticks carry over for tasks that still exist in the new schedule (tasks are matched by `key`; tasks that moved to different days start unticked);
- the old plan becomes `superseded`; **the plan id changes**, so always load the plan through `GET /study-plans/current` rather than caching an id for long;
- if the student opted in to exam-date notifications they get a push (variant `plan`).

Not rebuilt: a plan the student built with their own date (`exam_date_source: "request"`). For those, show a gentle banner when `official_date_differs` is true ("The official exam date is now 9 Dec 2026. Update your plan?") and rebuild by calling `POST /study-plans` with no `exam_date` and a new Idempotency-Key.

Show a one-time notice when `rebuilt` is not null ("Your plan was updated because the exam date changed from 9 Nov to 9 Dec. Your progress was kept where possible."). Rebuilding does not happen if the new date is more than 730 days away or has been withdrawn; the old plan is kept.

### 9.5 Errors

`400 exam_date_required`, `400 invalid_exam_date`, `409 idempotency_key_reused` (the key was used for a different exam), `404 exam_not_found`, `404 no_active_plan` (for `current`).

## 10. The inbox, the streak and the daily goal (phase 16)

These replace the mock adapters in the website (`src/lib/mock/inbox.ts`, `src/lib/mock/streak.ts`). The shapes are the ones the mocks already use, so no screen changes.

### 10.1 The inbox (the bell)

Every exam-date, reminder and "plan rebuilt" notification is also written to the student's inbox. **The inbox does not depend on push:** a student who never turned push on, or has no device, still gets the row for every exam they follow (and for their stage). Rows are written in the student's language (`preferred_language`) when the notification is created.

| Route | Answer |
|---|---|
| `GET /notifications/inbox?limit&cursor&unread_only` | `{ items, next_cursor, has_more }`, newest first. Item: `{ id, category, title, body, deep_link, created_at, read_at }` |
| `GET /notifications/inbox/unread-count` | `{ "count": 3 }` (cheap; poll it for the bell badge) |
| `POST /notifications/inbox/{id}/read` | the item with `read_at`; repeating keeps the first time |
| `POST /notifications/inbox/read-all` | `{ "marked": 3 }` |
| `DELETE /notifications/inbox/{id}` | `204` |

`category` is `exam_events` today (`announcement` and `general` come later). `deep_link` is an app path (`/dates?exam=ssc-cgl`, or `/study-plan` for a rebuilt plan); follow it only if it starts with `/` and not `//`. Someone else's id is `404 notification_not_found`. All answers are `Cache-Control: private, no-store`.

A push that arrives while the site is open is already in the inbox: do not add it locally when the real routes are on (that is what `addLocal` is for in the mock), or the row shows twice.

### 10.2 Streak and daily goal

| Route | Answer |
|---|---|
| `GET /users/me/streak` | `{ current_streak, longest_streak, last_7_days: [{ date, active, count }], today: { done, target, unit: "questions" } }` |
| `GET /users/me/daily-goal` | `{ target, unit: "questions", is_default }` |
| `PUT /users/me/daily-goal` | body `{ target: 1..500, unit?: "questions" }`, answers like the GET |

The rule: a day (India time, midnight to midnight) is **active** when the student answered at least their goal in tests they finished (submitted, or submitted by the timer). A daily quiz and an AI practice test are tests, so they count the same. Today does not break a run until the day is over. The streak is worked out from the attempts each time, not stored, so changing the goal changes which past days count. The default goal is 10 questions. The longest streak looks back about 800 days.

`last_7_days` runs from six days ago to today, oldest first. `count` is questions answered that day.

## 11. The daily quiz and announcements (phase 17)

### 11.1 Today's quiz (students)

`GET /exams/{slug}/daily-quiz` (signed in, never cached) answers

```json
{ "date": "2026-10-05", "test_id": "…", "title": "…", "question_count": 10,
  "duration_minutes": 15, "attempted": false, "in_progress_attempt_id": null }
```

- The date is the India date. The quiz changes at midnight India time.
- **404 `no_daily_quiz`** means there is no quiz today (none was set, or its test was archived). Show a calm "no quiz today", not an error. 404 `exam_not_found` for a bad slug.
- The quiz is an ordinary test: start it with `POST /tests/{test_id}/attempts`, answer and submit through the normal attempt routes. It is always a free test, so no purchase is needed.
- If `in_progress_attempt_id` is set, resume that attempt instead of starting another. `attempted` is true once the student has finished it (submitted, or submitted by the timer).
- Finishing it counts toward the streak like any finished test (section 10).

### 11.2 Announcements in the inbox and as push

- An announcement is an inbox row with `category: "announcement"` and a `deep_link` that is an app path (follow it only if it starts with `/` and not `//`). It reaches every student, or the students who follow the exam it names, whatever their push settings.
- **A second push category.** `GET /notifications/preferences` now lists `exam_events` **and** `announcements`, both off until the student turns them on (`PUT /notifications/preferences/announcements` with `{"enabled": true}`). The settings screen needs a switch for it.
- **The push message** has `data.type = "announcement"`, `data.announcement_id` and `data.deep_link` (empty when there is none). The website's `deepLinkFor` returns `/notifications` for any type it does not know, so when `data.type` is `announcement` and `data.deep_link` starts with `/`, open that path instead; otherwise `/notifications`. Keep `public/firebase-messaging-sw.js` (`pathFor`) in step.
- An announcement push counts toward the same daily limit as exam-date pushes, and respects quiet hours.

## 12. Current affairs (phase 19)

`GET /current-affairs?exam_slug=...` (signed in, `exam_slug` required) answers `{ "items": [...], "next_cursor": null, "has_more": false }`. Optional: `from` (India date, included), `topic_id`, `importance` (exactly 1, 2 or 3), `limit`, `cursor`. Cached privately for 60 seconds.

```json
{ "id": "...", "headline": "...", "summary": "...", "importance": 3,
  "topic": { "id": "...", "name": "..." }, "source_name": "PIB",
  "source_url": "https://...", "published_on": "2026-10-04", "language": "en" }
```

- Newest news first (day, then a stable order inside a day). Paging with `cursor` does not repeat or skip items when something is published in between.
- Only published items of that exam appear. `language` is the student's preferred language when the item has it, otherwise `en`: show it so a mixed feed is not confusing.
- `topic` is `null` when none was set. Open `source_url` in a new tab with `rel="noopener noreferrer"`.
- 404 `exam_not_found` for a bad slug; 422 for a bad `importance` or a missing `exam_slug`; 400 for a bad `cursor`.
- This matches the website's existing mock shape, so switching it from mock to real needs only the route flag.

## 13. AI tutor (phase 20a)

All routes need a signed-in student. They match the website's `lib/api/tutor.ts`, with one change: **the quota is its own now**, so read it from `GET /ai/tutor/quota?exam_slug=...` (or `GET /ai/quota?exam_slug=...&kind=tutor`) instead of the practice quota.

| Route | Answer |
|---|---|
| `POST /ai/tutor/sessions` `{exam_slug, title?}` | 201 `{id, title, exam_slug, created_at, message_count}`. Title defaults to "New chat" and becomes the first 48 characters of the first question. 409 `too_many_sessions` at 50 chats. |
| `GET /ai/tutor/sessions` | array of the same shape, newest first (never cached). |
| `GET /ai/tutor/sessions/{id}` | the session plus `messages: [{id, role: "student"\|"tutor", text, created_at, was_helpful}]`. |
| `POST /ai/tutor/sessions/{id}/messages` `{text}` | `{student, tutor, quota: {remaining, limit, resets_at}}`. |
| `POST /ai/tutor/sessions/{id}/feedback` `{message_id, was_helpful}` | 204. Only a tutor reply can be rated (409 `not_a_tutor_message`); it can be changed later. |
| `DELETE /ai/tutor/sessions/{id}` | 204. Deletes the chat and its messages. |
| `GET /ai/tutor/quota?exam_slug=` | `{remaining, limit, resets_at}` for today (India day). |

- `text` is 1 to 1000 characters (422 otherwise). A chat holds 100 messages (409 `session_full`: offer a new chat).
- Send an `Idempotency-Key` header on a message and reuse it on a retry after a dropped connection: the same answer comes back and nothing is charged twice.
- **Errors to show kindly:** 429 `ai_quota_exceeded` (`details.resets_at`, `details.limit`; a limit of 0 means the tutor is for students who bought the exam), 502 `tutor_unavailable` and 502 `tutor_reply_blocked` (neither stores the message nor costs anything: let the student try again or rephrase), 404 `session_not_found` (also for someone else's chat).
- Replies are plain text with optional `**bold**` and `-` bullets. They never contain links; do not turn text into links.
- Each reply costs one unit. The free and paid daily numbers are policy values (`tutor_free_daily_units`, `tutor_exam_daily_units`), placeholders until the owner confirms them.

## 14. Quiz from notes or a PDF (phase 20b)

Two routes, one job, polled like any practice test. **This differs from `lib/api/fromSource.ts`, which sends one multipart form: the backend has no multipart reader, so text is JSON and a PDF is the raw body.** All need a signed-in student and an `Idempotency-Key` header (400 `idempotency_key_required` without one). A retry with the same key returns the same job and charges once.

| Route | Body |
|---|---|
| `POST /ai/practice-tests/from-source` | JSON `{exam_slug, text, count, difficulty}` |
| `POST /ai/practice-tests/from-source/pdf?exam_slug=...&count=...&difficulty=...` | the PDF file as the body, `Content-Type: application/pdf` |

`count` is 1 to 100 (the exam's policy caps it, default 30: 400 `count_too_large`), `difficulty` is `easy`, `medium`, `hard` or `mixed` (default). Both answer **202** with the same job as `/ai/practice-tests`: `{job_id, status, test_id, test_status, requested, selected, error_code, created_at}`. Poll `GET /ai/practice-tests/{job_id}` (the same route), and when `test_status` is `ready` start the test with `POST /tests/{test_id}/attempts`.

- **Limits (the website's `SOURCE_LIMITS` are right):** text 200 to 20,000 characters, PDF up to 10 MB and 30 pages.
- **Refused on the request** (nothing is charged or stored): `text_too_short`, `text_too_long`, `empty_file`, `invalid_pdf`, `too_many_pages`, `unsafe_file` (the PDF has scripts or embedded files, or failed the antivirus check; tell the student to print it to a new PDF), `scan_unavailable` (try later), `unsupported_media_type`, 413 `file_too_large`, 404 `exam_not_found`, 429 `ai_quota_exceeded` or `rate_limited` (4 requests a minute).
- **Job ends `failed`** (the unit is given back): `no_text_layer` (a scanned PDF: say "paste the text instead"), `no_questions_generated` (the notes had too few facts or nothing usable), `model_unavailable`, `internal_error`. `partial` means fewer questions than asked: show how many (`selected`).
- **Quota:** the same AI quota as practice tests, one unit per request. Read it with `GET /ai/quota?exam_slug=...`.
- **Language:** the student's preferred language. The quiz is private: it never appears for anyone else, and does not change topic mastery or readiness. Each question's explanation (shown after submitting) ends with the sentence from the notes that backs the answer.
- Questions on a PDF's text only: images, tables read as images and scanned pages are not read.
