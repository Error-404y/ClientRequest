# ! maja !

Discord ticket and moderation bot for one or more servers. Every server's data stays separate.

## Features

- Ticket panel with a dropdown, private ticket channels, claim, transfer, labels, priorities, waiting state, inactivity handling, HTML transcripts and an archive.
- Moderation with case IDs: warn, timeout, kick, ban, unban, history, lookups, optional senior approval and private appeals.
- Staff availability, automatic assignment, statistics and a leaderboard.
- Native Discord AutoMod management.
- Health checks, error references and diagnostics for owners.

## Setup

1. Copy `.env.example` to `.env` and set `DISCORD_TOKEN`.
2. Install the dependencies: `python -m pip install -r requirements.txt`
3. Start the bot: `python main.py`
4. Invite the bot with the `bot` and `applications.commands` scopes. `/invite` builds the link.
5. In the server, run `/setup start` and choose the staff role.

Required permissions: Manage Channels, Manage Roles, Manage Server, Moderate Members, Kick Members, Ban Members, View Channels, Send Messages, Embed Links, Attach Files and Read Message History. Administrator is not needed.

## Commands

| Area | Commands |
| --- | --- |
| Setup | `/setup start`, `/setup status`, `/setup staff`, `/setup tickets`, `/setup autoassign`, `/setup admins`, `/setup repair`, `/setup reset`, `/add admin`, `/remove admin`, `/doctorz` |
| Members | `/help`, `/invite`, `/privacy`, `/setafkz`, `/appealz submit`, `/appealz view`, `/appealz details` |
| Tickets | `/waitingz`, `/transferz`, `/labelz`, `/availability`, `/availabilitylist`, `/stats`, `/leaderboard`, `/updatez`, `/ticketformz configure`, `/ticketformz status`, `/ticketformz remove` |
| Moderation | `/warnz`, `/warnremovez`, `/mutez`, `/kickz`, `/banz`, `/unbanz`, `/historyz`, `/infraction` |
| Approvals | `/approvalz configure`, `/approvalz status`, `/approvalz pending`, `/approvalz details`, `/appealz pending`, `/appealz review`, `/riskz user`, `/riskz server` |
| AutoMod | `/automodz setup`, `/automodz status`, `/automodz enable`, `/automodz disable`, `/automodz addword`, `/automodz removeword`, `/automodz exemptrole`, `/automodz exemptchannel` |
| Diagnostics | `/healthz`, `/debugz`, `/debugerror`, `/debugexport` |

## How Tickets Work

- Members pick a type in `#ticket`. One open ticket per type is allowed. A ticket closed recently is reopened instead of creating a new one.
- The first staff reply claims the ticket. Member replies set Waiting for Staff, staff replies set Waiting for User.
- Tickets waiting for the user get a warning after 24 hours of silence and close 24 hours later. Tickets waiting for staff escalate to the team.
- Closing archives the channel with an HTML transcript and notifies the member by direct message.

## Running in Production

- Python 3.10 or newer.
- Keep `DISCORD_TOKEN` in the environment or `.env`, never in the code.
- Back up `database.db`, `transcripts/` and `logs/`.
- Run under a process supervisor. Only one instance per folder can run at a time.
- Set `SUPPORT_SERVER_URL`, `PRIVACY_POLICY_URL` and `TERMS_OF_SERVICE_URL` in `.env` to show them in `/help` and `/privacy`. Publish the [Privacy Policy](PRIVACY_POLICY.md) and [Terms of Service](TERMS_OF_SERVICE.md) first.

## Development

```bash
python -m unittest discover -s tests -p "test_*.py"
```

```bash
ruff check .
```

Created by ! ZER and ! Unbekannt.
