# Goals page

`/grail` (menu entry **Grail**, between Talk and Quests) is where the owner sees the goals, opens a new one and decides what a
planning run proposes. Status: **experimental**, step 1 of 3. Files: `hub-web/goals.html`, `hub-web/i18n/goals/`.

Everything on it comes from the [goals API](api/goals.md) with the signed-in session. The page reads no files and has no endpoint of
its own, so the API master switch and the `goals.*` endpoint switches must be on. When one is off, or a change is refused, the page
shows the sentence the API answered with.

## What it does

| Part | Calls |
|---|---|
| All goals: one plate each, the cup filled by finished milestones, name, purpose, switch, quests that wait for someone. More than eight goals: smaller plates and a search field | `GET /goals` |
| New goal from one sentence | `POST /goals` |
| Switch one goal, or all goals | `PUT /goals/{id}/switch`, `PUT /goals/switch` |
| An opened goal (`/grail#goal/<id>`): its milestones in order, with their quests linked to the board | `GET /goals/{id}` |
| Plan next steps: says when it last ran and what it found, that a run is open, or why it cannot start (switched off, weekly budget used up, `409 plan_busy`) | `GET` and `POST /goals/{id}/plan` |
| The next question: pick an option, write your own words, or both (sent as `option — words`) | `…/waiting/{wid}/answer` |
| Drafts of quests with their brief and paths: Open or Discard. A draft that waits on another draft can be opened after it | `…/open`, `…/discard` |
| Milestone changes: Accept | `…/accept` |

- Text being typed is kept in the browser (`localStorage`, keys `avalon.goals.*`) until it is sent; a refusal keeps it too.
- The page reads again every 30 seconds, except while it is hidden or a field has the focus.
- Without a sign-in and in [demo mode](demo-mode.md) it is read only and shows no controls. The demo data has no goals and its API is off, so the page says so.
- All text of a goal, question or draft is escaped.

## Not there yet

- **Discarding a milestone change**: the API can only discard drafts. The change stays in the list until it is accepted.
- **Spent of the weekly budget**: no read answer carries it. Only the amount at which the budget switched a goal off is shown.
- **Questions and drafts counted in the list**: the list answer counts waiting quests only, so open a goal to see them.
- Progress by a measured number, answer-by dates, tokens, quests at once, the view over time and menu counts: the API does not have them.
- Step 2: talks and memory. Step 3: settings, files and the map.
