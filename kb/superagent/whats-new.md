---
title: "What's New"
description: "Recent updates, new features, and improvements to SuperAgent."
module: SuperAgent
category: "Help"
slug: "whats-new"
---

# What's New

Recent updates, new features, and improvements to SuperAgent.

## Live Avatars, Threads & External MCP Access — November 27, 2026

Agents can now show up as a live video avatar on calls, keep separate chat threads going at once, and be reached from outside tools through a new MCP server.

- **Avatars & chat** (2) — agents can be given a live video avatar with a Video call button in the chat header; all chats now show timestamps and date separators (Today, Yesterday)
- **Threads** (4) — support for multiple separate conversation sessions with the same agent; a new tab bar switches between the main chat, open threads, and a new thread draft; threads can open in a side pane for simultaneous viewing; threads can be renamed, archived, or deleted
- **External access** (2) — a new MCP server lets you manage and test your agents from external MCP clients; personal API tokens (Settings → API tokens) give read-only access to your own data
- **Also new** (3) — Google Sheets search for specific rows and columns; Jira search can count total matching issues and page through results; skills can return files as zip archives

## Smarter Group Automations & Workflows — November 20–25, 2026

Groups can now trigger on outside events, build workflows visually, and be managed entirely from chat.

- **Event triggers** (2) — agents can be triggered by events from Gmail, Google Calendar, Google Drive, Jira, and Salesforce; the Automate modal supports creating and editing event-triggered automations with advanced filters
- **Visual workflows** (2) — a loop studio links agents, people, and check steps into a workflow; a loop helper builds or edits workflows from plain text
- **Group automation management** (3) — a new Automation tab in group info schedules posts and sets up webhook triggers; weekly posts can run on multiple days; agents can list, edit, pause, resume, and stop group schedules and webhooks directly through chat
- **Slack** (2) — agents can post messages directly to their bound Slack channels from chat; agents can also send 1:1 messages, post to channels by name, and tag users to notify them
- **Also new** (2) — a "Schedule this" button turns any agent reply into a recurring task; a notification bell in the sidebar centralizes agent alerts and requests

## Agent Health, Skill Discovery & Access Control — November 16–18, 2026

Find the right skill faster, see which agents need attention, and share more precise edit access.

- **Needs you** (2) — a "Needs you" list surfaces agents with broken logins, failing tasks, or failing tools; an amber count pill in the sidebar shows how many items need action
- **Skill discovery** (2) — a new skill search finds usable skills across the company by name or description; Claude skills can be imported via `.zip`/`.skill` files with a change preview
- **Access control** (2) — agent owners can grant colleagues "Can edit" access to specific parts of an agent (instructions, skills, connectors); people with edit access can update an agent's instructions and settings directly from chat
- **Also improved** (2) — agents now search their memory more accurately via better ranking; long task lists now finish fully, showing progress and resuming without repeating completed items

## Father Agent, Live Monitoring & Connector Alerts — November 13, 2026

A new agent helps you build other agents, you can watch an agent's cloud computer live, and broken integrations now surface clearly.

- **Father Agent** (2) — a conversational Father Agent helps plan, build, and manage your other agents and skills; an existing agent's instructions/configuration can be copied to create a new one
- **Live monitoring** (2) — a read-only live view lets you watch an agent's cloud computer work in real time; owners get a daily check-up message (push/email/notice) if an agent has connection issues, failing runs, or is unused
- **Connector reliability** (3) — banners/notices appear when an integration needs reconnecting; users can ask an agent owner to reconnect via an "Ask owner" button; direct links jump straight to the integration that needs attention
- **Also new** (2) — skills can send email from the user's own Gmail after one-time approval; a Dark Theme is available under Settings → Appearance

## Audio Calls, a File Library & Artifacts — November 9, 2026

Groups can now talk out loud, and agent-created files get a proper home.

- **Group audio calls** (2) — group members can start audio calls with each other and agents in real time; transcripts, summaries, and decisions are saved automatically as a group file afterward
- **Library & Artifacts** (3) — a new Library page centralizes search, filter, and management of all uploaded files; a new Artifacts area stores Web pages, Dashboards, and Sheets; agents can create and edit Web pages and Sheets that open in a side panel
- **Also new** (1) — large pasted text (4,000+ characters) is now automatically handled as a file for the agent to read

## Files, Computer Use & the Organization Panel — November 2–5, 2026

Agents can now work with large, complex files directly, run tasks on a computer, and your organization gets a shared knowledge panel.

- **Files** (2) — agents can save large tool results as files to later read, search, and query; full-document reading now covers Excel, PDF, PowerPoint, Word, ODT, RTF, and EML
- **Organization panel** (1) — a new panel to manage company-wide knowledge, see an agent org chart, and hold shared context notes
- **Computer use** (1) — agents can use a computer to execute tasks, write files, and read data
- **Also improved** (2) — agents are smarter about handling a task themselves vs. asking another agent for help; chats with images or PDFs no longer fail outright if the selected model can't read that file type

## Slack: Channel-Only Replies & Sharper Handles — October 30 – November 2, 2026

Slack agents now reply only in channels, with per-channel handles and faster multi-channel setup.

- **What works differently** (2) — direct messages are no longer supported; agents only respond when @mentioned in a channel; links that open Slack in the browser were removed
- **Handles & channels** (3) — a customizable @handle per channel; agents only answer untagged thread replies when they're the intended recipient; add multiple channels at once using IDs, links, or names
- **Also improved** (2) — Slack user groups now keep @handle autocomplete accurate; "Try now" prompts and briefs reliably reach the chat composer even if the chat is still loading

## Superagent 2.0: It Works Like Chat — October 7, 2026

Superagent now looks and works like the chat app you already use. Your chats are on the left, the conversation is in the middle, and everything about an agent is on the right. Your agents are contacts, and people and agents can work together in one chat.

- **The new layout** (3) — three-pane layout (chat list, conversation, agent info panel); filter chips (All/Unread/Groups/Agents/Archived/Deleted); your own agent pinned at the top of the chat list; a short one-time guide video on first sign-in
- **Agents** (4) — agents are contacts: create one with **+ → New agent**; the new Agent info panel (replacing the old settings page) shows where it can talk, its `soul.md` instructions, connected apps/skills/web search, and its notebook; each agent keeps a persistent notebook of what you've taught it; **Clear chat** starts a fresh conversation while the agent keeps its memory, docs, and `soul.md`
- **Groups** (3) — people and agents share one chat; @mention an agent to assign it work, visible to everyone in the group; agents can hand off part of the work to another agent via @mention; agents can post to a group on a schedule

## Gupshup MCP: WhatsApp, SMS & RCS by Conversation — July 29, 2026

Connect your Gupshup Enterprise account once and run your messaging by asking. Get templates approved, launch and monitor campaigns, and read your analytics across WhatsApp, SMS and RCS, with 40 ready-made commands you reach by typing `/` in chat.

- **Templates** (3 commands) — draft, preview, submit for approval
- **Campaigns** (4 commands) — send, schedule, monitor, tune
- **Analytics** (5 commands) — delivery, performance, spend, quality rating
- **Getting Connected** (2 commands) — connect and configure channels

## Web Search, New Models & a Fresher Home — July 13, 2026

Search the live web from chat, try new models (`sa-1.6-terra` and `sa-1.6-luna`), follow the new Skills Guide, and start faster from a redesigned home screen — with richer HTML previews, Micro-Agent improvements, and admin analytics upgrades.

- **Web Search** (2 updates)
- **Micro-Agents** (1 update)
- **Chat History** (1 update)

## Dashboards & Templates — June 19, 2026

Build dashboards by chatting and share them your way, then launch ready-made agents from your home screen — with smarter hints right in the chat box.

- Dashboards (2), Templates (1), For Teams (1), While You Chat (1), Also New (2)

## Micro-Agents, Reimagined — May 22, 2026

Micro-Agents got a full makeover. Build specialized assistants, put them where your team or customers already work, and see how they're performing — all from one place.

- Micro-Agents (7), Also New (6), Smoother Day to Day (7), More Reliable (4)

## SuperAgent, Agent Sharing & Admin Controls — May 6, 2026

Richer agent distribution, custom integrations, and stronger admin controls.

- New Features (4), Improvements (4), Reliability (2)

## Docs, Channels & Integrations — March 19, 2026

Public documentation, messaging channels, and new integrations.

- New Features (4), Improvements (2)

## Feedback & Collaboration — March 4, 2026

Skill sharing, feedback portal, and credit system.

- New Features (2), Improvements (4)

## Recipes, Browser & Analytics — February 24, 2026

Workflow recipes, browser automation, and new integrations.

- New Features (5), Improvements (1)

## Agents & Personalization — January 22, 2026

Agents, custom instructions, and Gmail/Sheets integrations.

- New Features (4), Improvements (1)

## Platform Launch — December 12, 2025

SuperAgent goes live — AI chat, skills, history, and Google Drive.

- New Features (4)
