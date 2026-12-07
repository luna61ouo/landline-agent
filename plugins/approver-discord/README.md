# approver-discord

Approve landline-agent calls with a button in your Discord DMs.

It runs as its **own process** with the approver token; the agent's request
side never sees that token, so an AI asking for calls cannot approve itself.

1. Create a Discord application + bot, copy its token into `discord-bot-token`.
2. Invite the bot to a server you share (so it can DM you), find your user id.
3. `pip install "discord.py>=2.4" "aiohttp>=3.12.14"`
4. Copy `config.example.toml` to `config.toml`, fill in, then `python approver_discord.py config.toml`.

Only the configured user can press the buttons. A revised brief replaces the old
message, and expired requests are greyed out.

## What the card guarantees

- Only the Discord user in `approver_user_id` can press the buttons (`0` = nobody).
- Briefs longer than the card are shown in part **and** attached in full as `brief.txt`; the card says so.
- Each button carries the hash of the brief it showed. If the request was revised meanwhile, the press decides nothing and the card tells you to look at the newest one.
