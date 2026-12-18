# Orvo

A Telegram bot that does the work instead of describing it.

You send it a task in plain language — in Arabic or English. Orvo picks a tool, runs it,
reads the result, picks the next tool, and keeps going until the task is finished. It is an
agent loop, not a chat wrapper: the model decides, the machine acts, the model sees what
happened.

Anything that changes the machine (a shell command, writing a file, converting a file) stops
and shows you the exact command with a **Run / Cancel** button. Nothing mutating runs on its
own.

```
you:  ابحث عن أرخص تذكرة من القاهرة لإسطنبول الأسبوع الجاي
orvo: ✓ بحثت: cheapest flight cairo istanbul next week
      ✓ فتحت: https://...
      ... 3450 EGP على ...
```

## Tools

| tool | what it does | needs approval |
| --- | --- | --- |
| `web_fetch` | open a URL and return its readable text | no |
| `web_search` | search the web, return titles, links, snippets | no |
| `read_file` | read a text file on the machine | no |
| `list_dir` | list a directory | no |
| `shell` | run a shell command on the machine | **yes** |
| `write_file` | write or append to a file | **yes** |
| `convert` | convert files with ffmpeg / pandoc / libreoffice | **yes** |

Every tool that changes something asks first, in the chat, with the full command visible. The
approval is per call: after you press Run, the model gets the result and decides again, and
the next changing call asks again.

## Models

Orvo talks to any OpenAI-compatible endpoint, so you can switch models at any time:

```
/model openrouter/anthropic/claude-sonnet-4.5
/model openrouter/openai/gpt-5
/model openrouter/google/gemini-2.5-pro
/model openrouter/deepseek/deepseek-chat
/models      list what this host is configured for
/status      current model, providers with keys, work directory
```

Set the key for each provider in `/etc/orvo/env`. Keys stay on the machine; they are never
printed into the chat. With one OpenRouter key you get Claude, GPT, Gemini, DeepSeek, Grok and
others behind the same switch.

## Install

On any Linux machine with root (a small VPS, a free-tier VM, a spare box):

```sh
curl -fsSL https://raw.githubusercontent.com/rayah2rr-lang/orvo/main/install.sh -o install.sh
sudo TELEGRAM_BOT_TOKEN=123:abc OWNER_CHAT_ID=133388361 \
     OPENROUTER_API_KEY=sk-or-... sh install.sh
```

That installs python3 if it is missing, copies the code to `/opt/orvo`, writes
`/etc/orvo/env` (mode 0600), and starts it as a service: systemd, OpenRC, or `nohup` if
neither exists. Restart later with `systemctl restart orvo`.

From a checkout instead:

```sh
sudo sh install.sh
```

Then edit `/etc/orvo/env` if you need to change anything and restart the service.

### On a PaaS

Set `MODE=webhook`, `PUBLIC_URL` to the service URL, and `WEBHOOK_SECRET` to any random
string. Orvo serves `GET /` as a health check and accepts Telegram updates at
`/webhook/<secret>`, so a host that sleeps on idle still wakes when a message arrives.

## Commands

| command | effect |
| --- | --- |
| `/start`, `/help` | what it does |
| `/model <provider/model>` | switch model |
| `/models` | list configured providers |
| `/status` | model, keys present, work directory, mode |
| `/reset` | forget the conversation |

## Who can use it

`OWNER_CHAT_ID` is the only chat allowed. Anyone else gets "private bot" and no tools run.
The bot does not join groups and does not answer strangers.

## Files and state

Everything lives under `STATE_DIR` (default `./data`): `state.json` holds each chat's model,
history and the pending approval, and `work/` is the directory shell commands run in and
where relative file paths land.

## What it is not

- It does not act without your press on anything that changes something.
- It cannot reach a service that needs a login you have not given it.
- A shell on a machine is a shell: anything you approve runs with the bot's user, so read the
  command before you press Run. Run Orvo as a dedicated user on a box you would not mind
  rebuilding.

## Layout

```
orvo.py        the whole bot: agent loop, tools, Telegram, approvals
install.sh     installer and service setup
env.example    every setting, with placeholders
```
