# Chess Online Platform

## Overview

This project is a competitive online chess platform delivered as a Telegram bot with a web-based game interface.

## Recent Changes (November 9, 2025)

**Database Type Standardization & BOT Game Fixes:**

1. **tg_id Migration (BIGINT → TEXT):**
   - All `tg_id` columns migrated to TEXT type for consistency
   - Affected tables: users, games, results, game_moves, wallet_tx, mouse_stats, security_log
   - `normalize_tg_id()` returns `str` instead of `int`
   - Removed all `int(tg_id)` conversions from SQL operations
   - Updated init_db() schemas to create TEXT columns

2. **BOT Game Fixes:**
   - Fixed `black_tg_id` storage for BOT games: now saves `"BOT"` instead of NULL
   - Added idempotent migration to fix legacy BOT games (NULL → "BOT")
   - Prevents NOT NULL violation in `results` table when finishing BOT games
   - BOT games now complete successfully without database errors

3. **Cloudflare Turnstile Captcha Integration (CRITICAL FIX):**
   - **Problem**: WebSocket infinite reconnect loop with "[SECURITY] Captcha not passed" error
   - **Root cause**: Frontend attempted WebSocket connection before captcha verification
   - **Solution implemented**:
     - Added Turnstile script loading in index.html
     - Created `/api/match_info/{mid}` endpoint to detect bot games before WebSocket
     - Rewrote app.js captcha flow: shows modal for human games, auto-skips for BOT games
     - Added `captchaPassed` flag to prevent reconnect loops when captcha not verified
     - WebSocket only initializes after successful captcha or for BOT games
   - **Result**: Human games show captcha → verify → connect. BOT games auto-connect. No more loops.

4. **Frontend Message Handlers & Database Fixes (November 9, 2025 - Session 2):**
   - **Problem**: "Unknown message type: snapshot" and "Unknown message type: opponent_disconnected" errors
   - **Root cause**: Frontend missing handlers for server messages; backend had residual tg_id_int references
   - **Solution implemented**:
     - Added `handleSnapshot(data)` in app.js (lines 260-313): Initializes Chess.js game, Chessboard, player names, timers, and enables resign/draw buttons for reconnecting players
     - Added `handleOpponentDisconnected(data)` in app.js (lines 314-317): Shows timeout banner when opponent disconnects
     - Fixed `set_rating()` in database.py: Removed all `tg_id_int` references, now uses `tg_id` (TEXT) throughout
     - Fixed button ID mismatch: Event listeners now use correct camelCase IDs (`resignBtn`, `drawBtn`) matching HTML elements
   - **Result**: Game reconnect fully functional. Players can rejoin games, see board state, and use all controls. No more NameError crashes.

5. **BOT Game Crash Fix & Reconnect Implementation (November 9, 2025 - Session 3):**
   - **Problem**: BOT games crash with "cannot access local variable 'game_pgn'"; Page reload causes infinite connecting loop; Cloudflare Turnstile errors 400020/600030
   - **Root cause**: 
     - `game_pgn` only defined in non-bot branch but used later in UPDATE query
     - Tokens nullified after first connection, preventing reconnects
     - Turnstile domain mismatch and poor error handling
   - **Solution implemented**:
     - **BOT game fix**: Moved `game_pgn = getattr(match, "pgn", "") or ""` before is_bot_game check (logic.py line 254)
     - **Reconnect mechanism**: 
       - Backend already sends `uid_for_storage` in snapshot (web_handlers.py line 391)
       - Frontend saves reconnect_uid to localStorage on first snapshot (app.js lines 304-307)
       - Frontend uses stored_uid parameter for reconnects instead of expired token (app.js lines 217-228)
       - Backend authenticates via stored_uid matching white_tg/black_tg (web_handlers.py lines 255-265)
     - **Turnstile improvements**:
       - Added timeout-callback, error-callback with user-friendly messages (app.js lines 77, 104-124)
       - Configured retry: 'auto' with 8-second interval and appearance: 'always' (app.js lines 80-82)
       - Auto-reset widget after 5 seconds on error (app.js lines 119-123)
       - Specific guidance for 400020 (domain config) and 600xxx (network/blocker) errors
   - **Result**: BOT games complete successfully. Players can refresh page and continue playing. Clear Turnstile error messages with auto-retry.
   - **Note for deployment**: Add Replit domain (*.picard.replit.dev or custom domain) to Cloudflare Turnstile dashboard to fix error 400020.

6. **Timer & UI Fixes (November 9, 2025 - Session 4):**
   - **Problem**: BOT games show infinite captcha loading; Timers not updating; Desktop view requires scrolling
   - **Root cause**: 
     - Legacy BOT games missing is_bot_game flag in database
     - Timer update function using wrong element IDs (white-time/black-time instead of clock_w/clock_b)
     - Fixed-width layout on all screen sizes
   - **Solution implemented**:
     - **Database migration**: Added backfill migration to set is_bot_game=true for all games where black_tg_id='BOT' (database.py lines 366-375)
     - **Timer fix**: Changed updateTimers() to use correct IDs clock_w and clock_b matching HTML elements (app.js lines 514-515)
     - **Responsive design**: Added media queries for tablet (768px: 800px width) and desktop (1200px: 900px width) while keeping mobile at 100% (style.css lines 48-61)
     - **Debug logging**: Added logging to /api/match_info endpoint to verify is_bot_game detection (web_handlers.py lines 69-72)
   - **Result**: BOT games bypass captcha automatically. Timers update every 100ms. Desktop users see optimal width without scrolling.

7. **Reconnect & Fullscreen Fixes (November 9, 2025 - Session 5):**
   - **Problem**: Pieces not draggable after page reload/reconnect; Desktop view still constrained by max-width caps
   - **Root cause**: 
     - ChessBoard.js requires full board recreation to update draggable state
     - game_resume broadcast initially sent my_color causing opponents/spectators to flip orientation
     - CSS had hidden max-width: 800px rule in @media (min-width: 1600px)
   - **Solution implemented**:
     - **Reconnect mechanism (app.js lines 408-472, web_handlers.py lines 456-467)**:
       - game_resume payload sends fen, turn, player info, timers but NOT my_color
       - handleGameResume preserves existing myColor and amPlayer from snapshot (localStorage)
       - Board completely recreated: board.destroy() → new Chessboard(config)
       - Config uses preserved myColor for orientation and amPlayer for draggable
       - Enables resign/draw buttons and restarts timer tick
     - **Fullscreen CSS (style.css lines 272-277, 86-90)**:
       - Base: #board { width: 95vw; max-width: 100%; }
       - 1600px+: #board { width: 90vw; } with NO max-width cap
       - Removed all width constraints for true fullscreen on large monitors
   - **Result**: Players can refresh page and continue playing with full control. Board scales to 90-95vw on all screen sizes without scrolling. Opponents and spectators maintain correct orientation during reconnects.

It enables players to find ELO-rated matches, play timed games, track performance, and manage in-game currency via a wallet system. Key features include stake-based matchmaking, an advanced anti-cheat system with Stockfish analysis, and comprehensive player statistics. The platform aims to provide a robust and fair online chess experience with integrated economic incentives and anti-fraud measures.

## User Preferences

Preferred communication style: Simple, everyday language.

## System Architecture

### Backend Architecture

The backend utilizes FastAPI for web sockets and HTTP endpoints, and Aiogram 3.x for Telegram bot interactions, all powered by Python 3.11+ and Asyncio. Game logic relies on the `python-chess` library for move validation and Stockfish for post-game analysis (centipawn loss for anti-cheat). Game states are primarily held in memory for performance, with critical data periodically persisted to Redis and permanent records stored in PostgreSQL. WebSocket broadcasts facilitate real-time game updates.

### Frontend Architecture

The web interface is a vanilla JavaScript Single Page Application (SPA) using ChessBoard.js for board rendering and WebSockets for real-time communication. Client-side game state is managed with FEN notation, and Visibility API integration supports anti-cheat telemetry. The Telegram bot interface uses FSM-based conversation flows, inline keyboards, and deep linking, including a `/bot` command for AI (Stockfish) practice games.

### Database Architecture

PostgreSQL is used for persistent storage, chosen for scalability. The schema includes `users` (profiles, ELO, wallet balances, ban status), `games` (match records, PGN, FEN, stakes, outcomes, bot game flag), and `wallet_tx` (transaction ledger). A two-balance system (`balance_cents`, `locked_cents`) and atomic transactions with PostgreSQL row-level locking prevent double-spending. Redis (Upstash) serves as a cache for matchmaking queues, ephemeral game states, and user ratings, ensuring low latency.

### Real-Time Communication

A custom JSON-based WebSocket protocol handles real-time interactions, including moves, telemetry, and chat. All moves are server-validated. The platform implements a server-side, increment-based (Fischer timing) clock system with client synchronization.

### Anti-Cheat System (v4 - BALANCED)

The multi-layered anti-cheat system prioritizes preventing false positives. It includes:
- **Rating-Aware CPL Analysis**: Stockfish analysis with thresholds adjusted for player ELO and position complexity.
- **Mouse Movement Analysis**: Detects bot-like patterns (linearity, jitter, teleportation, speed).
- **Smart Blur Detection**: Monitors tab visibility with rating-adjusted multipliers.
- **Move Timing Analysis**: Identifies unnatural consistency or patterns in move timings.
- **Player Behavioral Profiling & Anomaly Detection**: Builds a baseline profile for each player and flags significant deviations in performance or play style.

The system requires multiple signals and sufficient game history (min 5 games, min 15 moves) before applying penalties, with a high ban threshold (45 suspicion points) and exclusions for admin users and bot games.

### Wallet & Economy

All financial amounts are handled in cents to prevent floating-point errors, using a `balance_cents` (available) and `locked_cents` (in-game) system. Transactions are atomic, leveraging PostgreSQL's row-level locking, and a `wallet_tx` table provides an immutable audit trail.

**Commission & Payout System:**
- Commission (10% configurable via `COMMISSION_BPS`) is taken from the TOTAL pot (both stakes combined)
- **Winner payout**: Receives their stake back + (total pot - commission - their stake) = net winnings
- **Example**: $10 game → Total pot $20 → Commission $2 → Winner gets $18 total ($8 net profit)
- **Loser payout**: Locked stake is automatically deducted via `wallet_locked_deduct()`
- **Draw payout**: Both players receive their stakes back with no commission
- **Stake locking**: Stakes are locked ONCE when both players connect to the game via WebSocket (not during matchmaking)
- This ensures single-lock behavior for all game types (/new matchmaking, /invite private games, /bot practice)

**Payment Integration:**
- Wallet addresses are NOT stored locally for security
- All payments are processed through external payment service integration
- Deposit/withdraw flows create pending requests that admin processes via payment service
- No hardcoded wallet addresses in codebase - all payment data managed by payment provider

### Matchmaking Algorithm

A new stake-based ELO pairing system matches players within pools defined by both rating and chosen stake amount ($0, $1, $5, $10). Players are only matched with others selecting the same stake. Funds are validated and locked automatically upon match creation.

## External Dependencies

### Third-Party Services

- **Upstash Redis**: Cloud-hosted Redis for matchmaking queues and game state caching.
- **PostgreSQL Database**: Primary relational database for persistent data.
- **Telegram Bot API**: Platform for bot interactions.
- **Cloudflare Turnstile**: CAPTCHA alternative for bot protection on WebSockets.

### Libraries & Packages

- `aiogram`: Telegram bot framework.
- `fastapi`: Web framework.
- `uvicorn`: ASGI server.
- `asyncpg`: PostgreSQL driver.
- `redis[asyncio]`: Redis client.
- `python-chess`: Chess logic and PGN handling.
- Stockfish binary: Chess engine for game analysis.
- `websockets`, `aiohttp`, `pydantic`, `nest_asyncio`.

### Environment Variables

Key environment variables include `BOT_TOKEN`, `REDIS_URL`, `DATABASE_URL`, `PUBLIC_BASE`, `WEBHOOK_SECRET`, `ADMIN_TG_ID`, `TURNSTILE_SECRET_KEY`, and various economic configuration parameters.

### External Binaries

- **Stockfish**: Local binary (`./stockfish`) used exclusively for post-game anti-cheat analysis.