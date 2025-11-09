# Chess Online Platform

## Overview

This project is a competitive online chess platform delivered as a Telegram bot with a web-based game interface. It enables players to find ELO-rated matches, play timed games, track performance, and manage in-game currency via a wallet system. Key features include stake-based matchmaking, an advanced anti-cheat system with Stockfish analysis, and comprehensive player statistics. The platform aims to provide a robust and fair online chess experience with integrated economic incentives and anti-fraud measures.

## User Preferences

Preferred communication style: Simple, everyday language.

## System Architecture

### Backend Architecture

The backend uses FastAPI for web sockets and HTTP endpoints, and Aiogram 3.x for Telegram bot interactions, all powered by Python 3.11+ and Asyncio. Game logic relies on `python-chess` for move validation and Stockfish for post-game analysis (centipawn loss for anti-cheat). Game states are primarily held in memory, with critical data persisted to Redis and PostgreSQL. WebSocket broadcasts facilitate real-time game updates.

### Frontend Architecture

The web interface is a vanilla JavaScript Single Page Application (SPA) using ChessBoard.js for board rendering and WebSockets for real-time communication. Client-side game state is managed with FEN notation. The Telegram bot interface uses FSM-based conversation flows, inline keyboards, and deep linking, including a `/bot` command for AI (Stockfish) practice games.

### Database Architecture

PostgreSQL is used for persistent storage, with schemas for `users` (profiles, ELO, wallet balances, ban status), `games` (match records, PGN, FEN, stakes, outcomes, bot game flag), and `wallet_tx` (transaction ledger). A two-balance system (`balance_cents`, `locked_cents`) and atomic transactions with PostgreSQL row-level locking prevent double-spending. Redis serves as a cache for matchmaking queues, ephemeral game states, and user ratings. `tg_id` columns are consistently of TEXT type across all tables.

### Real-Time Communication

A custom JSON-based WebSocket protocol handles real-time interactions, including moves, telemetry, and chat. All moves are server-validated. The platform implements a server-side, increment-based (Fischer timing) clock system with client synchronization.

### Anti-Cheat System (v4 - BALANCED)

The multi-layered anti-cheat system uses:
- Rating-Aware CPL Analysis (Stockfish)
- Mouse Movement Analysis
- Smart Blur Detection (tab visibility)
- Move Timing Analysis
- Player Behavioral Profiling & Anomaly Detection

It requires multiple signals and sufficient game history before applying penalties, with a high ban threshold and exclusions for admin users and bot games.

### Wallet & Economy

All financial amounts are handled in cents using `balance_cents` (available) and `locked_cents` (in-game). Transactions are atomic, leveraging PostgreSQL's row-level locking, and a `wallet_tx` table provides an immutable audit trail.
- **Commission**: 10% configurable, taken from the total pot.
- **Payout**: Winner receives stake + net winnings; Loser's stake is deducted; Draw returns stakes.
- **Stake locking**: Occurs once both players connect via WebSocket.
- **Payment Integration**: External services handle payments; wallet addresses are not stored locally.

### Matchmaking Algorithm

A stake-based ELO pairing system matches players within pools defined by both rating and chosen stake amount ($0, $1, $5, $10). Players are only matched with others selecting the same stake.

### UI/UX Decisions

The web interface is designed to be responsive, adapting to different screen sizes. Cloudflare Turnstile integration ensures bot protection without disrupting the user experience, allowing human games to proceed after captcha verification and BOT games to auto-connect. Reconnect mechanisms ensure seamless game continuation after page reloads.

## External Dependencies

### Third-Party Services

- **Upstash Redis**: Cloud-hosted Redis for matchmaking queues and game state caching.
- **PostgreSQL Database**: Primary relational database.
- **Telegram Bot API**: Platform for bot interactions.
- **Cloudflare Turnstile**: CAPTCHA alternative for bot protection on WebSockets.

### Libraries & Packages

- `aiogram`: Telegram bot framework.
- `fastapi`: Web framework.
- `uvicorn`: ASGI server.
- `asyncpg`: PostgreSQL driver.
- `redis[asyncio]`: Redis client.
- `python-chess`: Chess logic and PGN handling.
- `websockets`, `aiohttp`, `pydantic`, `nest_asyncio`.

### Environment Variables

Key environment variables include `BOT_TOKEN`, `REDIS_URL`, `DATABASE_URL`, `PUBLIC_BASE`, `WEBHOOK_SECRET`, `ADMIN_TG_ID`, `TURNSTILE_SECRET_KEY`, and various economic configuration parameters.

### External Binaries

- **Stockfish**: Local binary (`./stockfish`) used exclusively for post-game anti-cheat analysis.