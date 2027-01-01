# Goals page

`/grail` (menu entry **Grail**, between Talk and Quests) is where the owner sees the goals, opens a new one and decides what a
planning run proposes. Status: **experimental**, all three steps. Files: `hub-web/goals.html`, `hub-web/i18n/goals/`.

Everything on it comes from the [goals API](api/goals.md) with the signed-in session. The page reads no files and has no endpoint of
its own, so the API master switch and the `goals.*` endpoint switches must be on. When one is off, or a change is refused, the page
shows the sentence the API answered with.

## What it does

| Part | Calls |
|---|---|
| All goals: one plate each, the cup filled by finished milestones, name, purpose, switch, quests that wait for someone. More than eight goals: smaller plates and a search field | `GET /goals` |
| New goal from one sentence | `POST /goals` |
| Switch one goal, or all goals | `PUT /goals/{id}/switch`, `PUT /goals/switch` |
| An opened goal (`/grail#goal/<id>`, tab Plan): its milestones in order, with their quests linked to the board | `GET /goals/{id}` |
| Plan next steps: says when it last ran and what it found, that a run is open, or why it cannot start (switched off, weekly budget used up, `409 plan_busy`) | `GET` and `POST /goals/{id}/plan` |
| The next question: pick an option, write your own words, or both (sent as `option — words`) | `…/waiting/{wid}/answer` |
| Drafts of quests with their brief and paths: Open or Discard. A draft that waits on another draft can be opened after it | `…/open`, `…/discard` |
| Milestone changes: Accept | `…/accept` |
| Tab Talk (`#goal/<id>/talk`): start, messages, finish, earlier talks. One talk has its own address, `…/talk/<session>` | `…/talks`, `…/talks/{sid}`, `…/messages`, `…/finish` |
| What a talk saved, with Undo; what it did not save and why; proposals of a first talk: Accept or Dismiss | `…/memory/undo`, `…/talks/{sid}/waiting/{n}` |
| Tab Memory (`#goal/<id>/memory`): decided, not doing and the instructions. Correct, Remove, and Undo for the last change | `…/memory/{entry}`, `…/memory/undo`, `PUT …/instructions` |
| Milestones on the tab Plan: add, edit (name, short name, where it stands), move up or down one place | `POST …/milestones`, `PATCH …/milestones/{n}` |
| Tab Files (`#goal/<id>/files`): upload a file up to 47 KB, link a folder with patterns, remove either after a second press | `…/files`, `…/files/link`, `…/files/{file}` |
| Tab Settings (`#goal/<id>/settings`): approval, automation, weekly budget, vendors, project and the limits. Each shows its value and what it does, and is saved on its own; a refusal stands at its row | `PATCH /goals/{id}` |

- While a model works on a message or a finish, the talk says so, also after a reload or a cut connection (`pending` in the API). Why the last one failed comes from `failed`, until the next one starts or the site restarts. The words stay in the field until they stand in the talk.
- A finish is refused while a message is typed but not sent.
- The API names a memory entry by its position, which moves. So before a change the page reads the goal again and finds the entry by its content (of several equal ones, the same one), and sends the `rev` it read. If the entry or the instructions were changed or removed meanwhile, also in the last moment, nothing is saved.
- The Undo line on Memory is kept in this browser. The API has no undo for the instructions: the page writes the earlier text back, but only if nobody changed it since.
- No read answer has the settings. So the tab Settings sends `PATCH` with an empty object, which answers with all of them. It does so when the tab opens and after a change, not every 30 seconds. Nothing is written, except for a goal file that has no weekly budget or was formatted by hand: that is saved once in the usual form.
- **What belongs to a milestone moves with it**: its quests (finished ones too), waiting drafts and changes, and what other milestones need, also in other goals. A waiting draft also follows a new name. A waiting new order names only the milestones it knew: those added later keep their places when it is accepted, and the page shows the order that comes out.
- The API names a milestone by its position. The page reads the goal again before each change, finds the milestone by its `key` and sends the `rev` that stands at each milestone. The `key` moves along with its milestone, so two with the same words stay apart. If any milestone changed meanwhile, also in the last moment, nothing is saved. A move is `PATCH` with `{"position": 1, "rev": "…"}`: `position` counts from 0 and stands without other fields. It needs both switches, `goals.milestones.edit` and `goals.milestones.order`: with either off, nothing moves and the page says which one. `rev` is optional for other callers.
- One request may have 64 KB. The page measures it before it sends, so a file just under 47 KB with a long description is refused with that reason.
- Two linked folders may lie in each other. Each has its own files in the list, and removing one leaves the other as it is.
- Text being typed is kept in the browser until it is sent; a refusal keeps it too. Each tab has its own copy (`sessionStorage`, keys `avalon.goals.*`); `localStorage` has the newest for a tab opened later. A tab clears that one only if it holds the tab's own words.
- When the connection is cut and nobody can say if a message arrived, the page keeps note of it and looks again before the next message or the finish.
- The page reads again every 30 seconds, except while it is hidden or a field has the focus.
- Without a sign-in and in [demo mode](demo-mode.md) it is read only and shows no controls. The demo data has no goals and its API is off, so the page says so.
- All text of a goal, question or draft is escaped.

## Not there yet

- **Discarding a milestone change**: the API can only discard drafts. The change stays in the list until it is accepted.
- **Spent of the weekly budget**: no read answer carries it. Only the amount at which the budget switched a goal off is shown, and the present sum when switching on is refused.
- **Questions and drafts counted in the list**: the list answer counts waiting quests only, so open a goal to see them.
- Progress by a measured number, answer-by dates, tokens, quests at once, the view over time and menu counts: the API does not have them.
- Adding a memory entry by hand: say it in a talk.
- Removing a milestone, and changing what it needs: the API has no removal, and the read answer leaves `needs` out.
- A list of vendors and projects to pick from: the API has none, so their ids are typed. An unknown project is refused with the known ones; an unknown vendor is not.
- The settings `name`, `purpose`, `data_boundary`, `drive_copy` and `relations`, and the content of a file.
- The map.
