# Render maintenance scheduler

Keep Render maintenance on your Postgres databases and Key Value instances inside your own maintenance window. Render schedules maintenance with a deadline, and you can move it to any time before that deadline. This cron job checks scheduled maintenance every few hours and compares it with the window you set. Maintenance outside your window gets a warning in Slack, and the job can also move it into your window for you.

> [!NOTE]
> This project is a reference implementation, provided as-is for learning and experimentation. It is not covered by Render's support services, uptime SLAs, or any other service level agreements.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/render-examples/render-maintenance-scheduler)

It has two modes:

- **`notify` (default):** warns you, and changes nothing.
- **`reschedule`:** moves the maintenance into your window, checks that Render applied the change, and tells you the result.

A warning in Slack looks like this. The resource name links to the resource in the Render Dashboard, and the bar on the left is colored by outcome.

```
⚠️ Maintenance outside your window for Postgres main-db
┃ Scheduled for                 Must happen before
┃ Wed Jan 13 2027, 10:10 EST    Fri Feb 12 2027, 10:10 EST
┃ Jan 13, 15:10 UTC             Feb 12, 15:10 UTC
┃ Next window that fits
┃ Sat Dec 19 2026, 02:00 EST
┃ Dec 19, 07:00 UTC
┃ Not changed: the job is in notify mode. Reschedule it in the Dashboard, or set MODE to reschedule.
┃ New · Maintenance · run mrn-...
```

## Contents

- [What gets deployed](#what-gets-deployed)
- [Deploy](#deploy)
  1. [Create a Render API key](#1-create-a-render-api-key)
  2. [Create the Slack app (optional)](#2-create-the-slack-app-optional)
  3. [Deploy the Blueprint](#3-deploy-the-blueprint)
  4. [Check that it works](#4-check-that-it-works)
  5. [Turn on rescheduling (optional)](#5-turn-on-rescheduling-optional)
- [Set your maintenance window](#set-your-maintenance-window)
- [Spread out maintenance](#spread-out-maintenance)
- [Configuration reference](#configuration-reference)
- [Slack messages](#slack-messages)
- [How it works](#how-it-works)
- [Run locally](#run-locally)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## What gets deployed

| Resource | Type | Plan | Purpose |
| --- | --- | --- | --- |
| `maintenance-scheduler` | Cron job (Python) | Starter | Runs `scheduler.py` every 8 hours. Cron jobs are billed for the time they run, and each run takes seconds. |
| `maintenance-scheduler-state` | Key Value | Free | Remembers which maintenance runs were posted to Slack, so later posts can reply in threads. Not needed without Slack. |

## Deploy

You need:

- A Render account with the Postgres databases and Key Value instances you want to watch.
- Optional: a Slack workspace where you can create and install apps. Some workspaces require an admin to approve new apps.

Collect the values in steps 1 and 2 first: the deploy form in step 3 asks for them.

### 1. Create a Render API key

The job calls the Render API with an API key. Create one as described in Render's [API key docs](https://render.com/docs/api#1-create-an-api-key). Render shows the key only once, so keep it for step 3.

The key needs:

- **Read** access to your Postgres databases and Key Value instances. The job reads their maintenance, and looks up their names for messages.
- **Write** access to the same resources, but only for `reschedule` mode, which moves maintenance with `PATCH /v1/maintenance/{id}`.

If you can, use a key scoped to one workspace with only these permissions. Render's docs don't name a separate permission for maintenance, so start in `notify` mode and check that the job sees your maintenance runs (step 4).

A classic (unscoped) key can see every workspace you belong to. To limit the job to some workspaces, see `ownerIds` in [maintenance.json](#maintenancejson).

### 2. Create the Slack app (optional)

Skip this step if you only want results in the cron job's logs. You can also add Slack later.

The job posts with a Slack app's bot token. You need two values from this step: the **bot token** (`xoxb-...`) and the **channel ID** (`C...`).

#### Create the app from a manifest

1. Go to [api.slack.com/apps](https://api.slack.com/apps) and click **Create New App**.
2. Choose **From a manifest**, pick your workspace, and click **Next**.
3. Select the **YAML** tab, replace its contents with the manifest below, and click **Next**, then **Create**.

   ```yaml
   display_information:
     name: Maintenance Scheduler
     description: Warns about Render maintenance outside your maintenance window.
   features:
     bot_user:
       display_name: Maintenance Scheduler
       always_online: false
   oauth_config:
     scopes:
       bot:
         - chat:write
   settings:
     org_deploy_enabled: false
     socket_mode_enabled: false
     token_rotation_enabled: false
   ```

   The only permission the app needs is `chat:write`, which lets it post in channels it is a member of. It can't read messages.

   To post in public channels without inviting the app, also add `chat:write.public` under `scopes.bot`.

4. Optional: under **Basic Information → Display Information**, upload an icon.

#### Install the app and copy the bot token

1. In the app's settings, open **OAuth & Permissions** and click **Install to Workspace**, then **Allow**. If your workspace requires approval, Slack sends the request to an admin. Continue once they approve it.
2. On the same page, copy the **Bot User OAuth Token**. It starts with `xoxb-`. This is `SLACK_BOT_TOKEN`.

Treat the token like a password. Enter it only in the Render deploy form or the Dashboard, never in a file in your repository. If it leaks, revoke it under **OAuth & Permissions** and reinstall the app to get a new one.

#### Add the app to a channel

Create a channel for the notifications, or pick an existing one. Then add the app in one of these ways:

- In the channel, send `/invite @Maintenance Scheduler`.
- Or click the channel name at the top, open **Integrations**, and click **Add an App**.

Private channels always need this. Public channels need it too, unless you added `chat:write.public`.

#### Copy the channel ID

The job needs the channel's ID, not its name.

1. Click the channel name at the top of the channel.
2. At the bottom of the **About** tab, find **Channel ID**, for example `C0123456789`, and copy it. This is `SLACK_CHANNEL`.

You can also right-click the channel in the sidebar, choose **Copy link**, and take the last part of the link.

### 3. Deploy the Blueprint

1. Click **Deploy to Render** at the top of this page.
2. Fill in the form. Only `RENDER_API_KEY` is required:

   | Variable | Value |
   | --- | --- |
   | `RENDER_API_KEY` | The API key from step 1. |
   | `MAINTENANCE_WINDOW` | When maintenance may run, for example `sat,sun 02:00-05:00`. See [the format](#set-your-maintenance-window). Leave empty for Saturdays and Sundays, 02:00 to 05:00. |
   | `MAINTENANCE_TIMEZONE` | The window's time zone, for example `Europe/London`. Leave empty for `America/New_York`. |
   | `MODE` | Leave empty (or enter `notify`) to start with warnings only. |
   | `SLACK_BOT_TOKEN` | The bot token from step 2 (`xoxb-...`). Leave empty to turn Slack off. |
   | `SLACK_CHANNEL` | The channel ID from step 2 (`C...`). Leave empty to turn Slack off. |

3. Click **Deploy Blueprint**. Render creates the cron job and the Key Value instance.

You can change any of these values later on the cron job's **Environment** page. Changes apply from the next run.

To change the schedule, give single resources their own windows, or deploy from your own copy of the code, fork this repository and create the Blueprint from your fork instead: in the [Render Dashboard](https://dashboard.render.com), click **New → Blueprint** and connect the fork.

### 4. Check that it works

The cron job first runs at the next scheduled time (00:00, 08:00 or 16:00 UTC). To run it now:

1. Open the `maintenance-scheduler` cron job in the Dashboard.
2. Click **Trigger Run**.
3. Open **Logs**. A healthy run logs `mode: notify`, your window (for example `default window: sat,sun 02:00-05:00 (America/New_York)`), then `found N scheduled maintenance run(s) on Postgres or Key Value`, then one line per maintenance run.

If you have maintenance outside your window, a warning appears in your Slack channel. If you have no scheduled maintenance, the job logs `found 0` and posts nothing. That's normal. If something fails, see [Troubleshooting](#troubleshooting).

### 5. Turn on rescheduling (optional)

When the warnings look right, you can let the job move maintenance for you. On the cron job's **Environment** page, set `MODE` to `reschedule` and save. The next run moves maintenance into your window.

To go back to warnings only, set `MODE` to `notify`, or clear it.

## Set your maintenance window

Set `MAINTENANCE_WINDOW` to one or more windows, separated by `;`. Each window is optional days, then a start and end time in 24-hour `HH:MM`:

| Value | Meaning |
| --- | --- |
| `sat,sun 02:00-05:00` | Saturdays and Sundays, 02:00 to 05:00. |
| `mon-fri 23:00-01:00` | Weeknights from 23:00, running past midnight to 01:00. |
| `03:00-04:00` | Every day, 03:00 to 04:00. |
| `sat 02:00-06:00; wed 22:00-23:30` | Two windows. |

Days are `mon`, `tue`, `wed`, `thu`, `fri`, `sat` and `sun`. Use commas for a list and `-` for a range. A range like `fri-mon` wraps past Sunday. Days are the days a window *opens* on: `sat 23:00-02:00` opens on Saturday night and closes on Sunday.

Set `MAINTENANCE_TIMEZONE` to an [IANA time zone name](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones), such as `America/Los_Angeles` or `Europe/Berlin`. Daylight saving time is handled.

Maintenance is scheduled at the *start* of a window. The job doesn't know how long maintenance takes, so make your windows long enough.

`MAINTENANCE_WINDOW` and `MAINTENANCE_TIMEZONE` apply to every resource the API key can see. For more control, such as a different window for one database or skipping some resources, edit [maintenance.json](#maintenancejson) in your fork.

## Spread out maintenance

By default, every run the job moves goes to the start of the same window, so all your databases restart at once. To spread them out, set two variables on the Environment page:

| Variable | Example | Meaning |
| --- | --- | --- |
| `STAGGER_MINUTES` | `20` | Start runs at least this many minutes apart. `0` or empty is off. |
| `STAGGER_END_BUFFER_MINUTES` | `30` | Start nothing later than this many minutes before the window closes, so the last run can finish inside it. |

With a window of `sun 06:00-08:00` and the example values, runs start at 06:00, 06:20, 06:40, 07:00 and 07:20. That is five runs per Sunday.

- Runs with the earliest deadline get the earliest start times.
- When a window is full, runs go to the next window that opens before their deadline. If there is none, the run stays at Render's time and the job warns that every start time before the deadline is taken. Reschedule those runs in the Dashboard.
- Runs already inside the window keep their time if they are far enough from the others. A run less than `STAGGER_MINUTES` from another is moved to a free start time. In `notify` mode the job reports it instead.
- A run inside the window but in the last `STAGGER_END_BUFFER_MINUTES` is moved earlier.
- The gap counts across all resources the job handles, whatever window they use.

## Configuration reference

### Environment variables

Set these on the cron job's **Environment** page. The deploy form asks for the first six.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RENDER_API_KEY` | (required) | Render API key. |
| `MAINTENANCE_WINDOW` | from `maintenance.json` | When maintenance may run. See [Set your maintenance window](#set-your-maintenance-window). Replaces the `default` policy in `maintenance.json`. |
| `MAINTENANCE_TIMEZONE` | from `maintenance.json` | IANA time zone for the window. |
| `MODE` | `notify` | `notify` warns and changes nothing. `reschedule` moves maintenance into your window. |
| `SLACK_BOT_TOKEN` | (empty) | Slack bot token, `xoxb-...`. Slack is on only when this and `SLACK_CHANNEL` are both set. |
| `SLACK_CHANNEL` | (empty) | Slack channel ID, `C...`. |
| `SLACK_NOTIFY` | `every_run` | How often to post a run that needs attention. See [How often it posts](#how-often-it-posts). |
| `REDIS_URL` | from the Blueprint | Key Value connection string, for Slack threads and `on_change`. |
| `MAINTENANCE_CONFIG` | (empty) | The whole of `maintenance.json` as a JSON string. If set, the job uses it instead of the file. |
| `MAINTENANCE_CONFIG_FILE` | `maintenance.json` | Path of the config file. |
| `STAGGER_MINUTES` | `0` (off) | Start runs at least this many minutes apart. See [Spread out maintenance](#spread-out-maintenance). |
| `STAGGER_END_BUFFER_MINUTES` | `0` | With `STAGGER_MINUTES` set, start nothing later than this many minutes before a window closes. |
| `VERIFY_SECONDS` | `60` | In `reschedule` mode, how long to wait for Render to show the new time before reporting a failure. |

### Schedule

The job runs every 8 hours, at 00:00, 08:00 and 16:00 UTC. To change that, fork the repository and edit `schedule` in `render.yaml`. It takes a cron expression in UTC, for example `0 */4 * * *` for every 4 hours or `0 6 * * *` for daily at 06:00 UTC.

Checking less often means the job may see new maintenance hours after Render schedules it. Maintenance that Render schedules less than one interval ahead can start before the job sees it.

### maintenance.json

`maintenance.json` holds the full configuration. `MAINTENANCE_WINDOW` and `MAINTENANCE_TIMEZONE`, when set, replace its `default` policy and leave the rest. A fuller example:

```json
{
  "default": {
    "timezone": "America/New_York",
    "windows": [{ "days": ["sat", "sun"], "start": "02:00", "end": "05:00" }]
  },
  "resources": {
    "dpg-abc123": {
      "timezone": "Europe/Berlin",
      "windows": [{ "days": ["wed"], "start": "23:00", "end": "01:00" }]
    }
  },
  "excludeResourceIds": ["red-xyz789"],
  "ownerIds": ["tea-..."],
  "strategy": "earliest",
  "minLeadMinutes": 60,
  "horizonDays": 60,
  "staggerMinutes": 0,
  "staggerEndBufferMinutes": 0
}
```

| Field | Meaning |
| --- | --- |
| `default` | Policy for every resource not listed in `resources`. Leave it out to manage only the resources you list. |
| `resources` | Policies for single resources, keyed by Postgres (`dpg-`) or Key Value (`red-`) ID. You can find the ID in the resource's Dashboard URL. |
| `timezone` | IANA time zone name. |
| `windows[].days` | Days the window opens on, `mon` to `sun`. Leave it out for every day. |
| `windows[].start` / `end` | Local times in 24-hour `HH:MM`. If `end` is not after `start`, the window runs past midnight. A policy can have several windows. |
| `excludeResourceIds` | Resources the job never touches or posts about. |
| `ownerIds` | Workspace IDs (`tea-...`) to limit the search to. Only needed with a classic API key. |
| `strategy` | Which window to pick: `earliest` (the first that fits), `nearest` (closest to Render's original time) or `latest` (as late as the deadline allows). |
| `minLeadMinutes` | Never schedule closer to now than this. Default 60. |
| `horizonDays` | How far ahead to look when a run has no deadline. Default 60. |
| `staggerMinutes` / `staggerEndBufferMinutes` | Same as `STAGGER_MINUTES` and `STAGGER_END_BUFFER_MINUTES`. The variables win when set. |

If you deployed with the button, you can still use these options without forking: put the whole JSON in `MAINTENANCE_CONFIG`.

## Slack messages

| Headline | Color | When |
| --- | --- | --- |
| :warning: Maintenance outside your window | Amber | `notify` mode: a run is outside your window. Shows the next window that fits. |
| :warning: Maintenance too close to other maintenance | Amber | `notify` mode with `STAGGER_MINUTES` set: a run inside your window starts less than `STAGGER_MINUTES` from another. Shows the next free start time. |
| :warning: No maintenance window before the deadline | Amber | No window opens before the run's deadline, or every start time before it is taken, so it stays at Render's time. |
| :white_check_mark: Maintenance moved into your window | Green | `reschedule` mode: the run was moved and Render shows the new time. |
| :x: Could not reschedule maintenance | Red | `reschedule` mode: Render rejected the change. The message includes Render's error. |
| :x: Reschedule did not take effect | Red | `reschedule` mode: the new time didn't show up within `VERIFY_SECONDS`. |
| :calendar: Maintenance already in your window | Blue | A new run that needs nothing. Posted once. |

Each message names the resource and its type, and links to it in the Dashboard. Times are shown in the window's time zone, with UTC below. The footer says whether the post is **New**, a **Reminder** or an **Update**, with the maintenance run ID.

Later posts about a run reply in the thread of its first post, and are also sent to the channel. Each run's history stays in one thread.

### How often it posts

Set `SLACK_NOTIFY` on the Environment page:

| Value | Behavior |
| --- | --- |
| `every_run` (default) | A run that needs attention is posted each time the job runs, as a *Reminder*, until it is resolved. |
| `on_change` | Each run is posted once, and again only when its outcome changes, for example when you switch from `notify` to `reschedule`. |

A run is resolved once it is inside your window. The job posts that once and then stops. A run the job moved is posted once, with the result.

The job uses the Key Value instance (`REDIS_URL`) to remember what it posted. Without it, the job can't tell new runs from old ones: it posts every run that needs attention each time, with no threads, and doesn't post runs already inside your window. `on_change` needs the Key Value instance; without it, the job logs a warning and uses `every_run`.

The free Key Value plan keeps data in memory only. After a restart, each open maintenance run starts a new thread. Use a paid plan if that matters.

## How it works

Each time the cron job runs, it:

1. Lists maintenance runs in the `scheduled` state with `GET /v1/maintenance`, and keeps the ones on Postgres (`dpg-`) and Key Value (`red-`) resources.
2. Finds the window for each run's resource.
3. Leaves the run alone if its scheduled time is already inside a window.
4. Otherwise picks a window start at least `minLeadMinutes` from now and before the run's deadline (`pendingMaintenanceBy`). In `notify` mode it reports that time. In `reschedule` mode it moves the run there with `PATCH /v1/maintenance/{id}`, then polls the run until Render shows the new time.
5. Warns, and leaves the run alone, if no window opens before the deadline.
6. With `STAGGER_MINUTES` set, plans all runs together instead of one at a time, as described in [Spread out maintenance](#spread-out-maintenance).
7. Posts the results to Slack, if Slack is set up. Results always go to the cron job's logs too.

The job uses only the Python standard library, plus `tzdata` for time zones and `redis` for the Key Value instance.

## Run locally

You need Python 3.9 or later.

```bash
pip install -r requirements.txt
```

```bash
RENDER_API_KEY=rnd_... MAINTENANCE_WINDOW="sat,sun 02:00-05:00" python3 scheduler.py
```

To test Slack too, also set `SLACK_BOT_TOKEN` and `SLACK_CHANNEL`. Without `REDIS_URL`, every warning is posted on every run.

Run the tests:

```bash
python3 -m unittest -v
```

## Troubleshooting

Problems show up in the cron job's **Logs**. A run with a failed reschedule exits with status 1, so it shows as failed in the Dashboard. A missing API key, an unknown `MODE` or a bad window exits with status 2.

| Log message | Fix |
| --- | --- |
| `RENDER_API_KEY is not set` | Set it on the cron job's **Environment** page. |
| `bad maintenance window config: ...` | Fix `MAINTENANCE_WINDOW`, `MAINTENANCE_TIMEZONE` or `maintenance.json`. The message says what's wrong. |
| `HTTP 401` from the Render API | The API key is wrong or was revoked. Create a new one. |
| `HTTP 403`, or `could not look up ... (needs Read on it?)` | The key lacks access to that resource. Give it Read (and Write for `reschedule`). Without Read, messages show the bare ID instead of the name. |
| `found 0 scheduled maintenance run(s) on Postgres or Key Value` | Nothing is scheduled on them, or the key can't see the workspace. Check `ownerIds` if you set it. |
| `skipped N on other resource types` | Maintenance on services, which the job doesn't handle. Reschedule those in the Dashboard if needed. |
| `no policy for this resource, leaving it` | The resource is in `excludeResourceIds`, or there is no `default` policy and the resource isn't in `resources`. |
| `MODE must be one of notify, reschedule` | Fix the `MODE` value on the Environment page. |
| `notify mode without Slack` | Slack isn't set up, so results go only to the logs. Set `SLACK_BOT_TOKEN` and `SLACK_CHANNEL`. |
| `Slack is off: set both SLACK_BOT_TOKEN and SLACK_CHANNEL` | Only one of the two is set. |
| `Slack post failed: not_in_channel` | Add the app to the channel ([see step 2](#add-the-app-to-a-channel)), or add the `chat:write.public` scope and reinstall the app. |
| `Slack post failed: channel_not_found` | `SLACK_CHANNEL` must be the channel ID (`C...`), not its name. For a private channel, add the app to it first. |
| `Slack post failed: invalid_auth` or `not_authed` | `SLACK_BOT_TOKEN` is wrong or was revoked. Copy the token from **OAuth & Permissions** again. |
| `Slack post failed: missing_scope` | Add `chat:write` to the app's bot scopes and reinstall it. |
| `Reschedule NOT applied` | The scheduled time didn't change within `VERIFY_SECONDS`. Check the maintenance in the Dashboard and reschedule it there if needed. |

A failed Slack post doesn't fail the job. The job tries the post again on the next run.

## License

[MIT](LICENSE)
