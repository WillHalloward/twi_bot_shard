# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Twi Bot Shard (Cognita) is a Discord bot for "The Wandering Inn" community, built with discord.py and PostgreSQL. The bot uses a modular cog architecture with SQLAlchemy ORM, dependency injection via a service container, and the repository pattern for database access.

## Common Development Commands

### Running the bot
```bash
python main.py
```

### Linting and formatting
```bash
# Run linter to check code style
ruff check .

# Format code
ruff format .

# Run type checking
mypy .
```

### Testing
```bash
# Run all tests using pytest
ENVIRONMENT=testing pytest tests/
# Or with verbose output: pytest tests/ -v

# Run a single test file
ENVIRONMENT=testing pytest tests/test_cogs.py -v

# Run a specific test function
ENVIRONMENT=testing pytest tests/test_cogs.py::test_cog_loading -v

# Run with coverage
ENVIRONMENT=testing pytest tests/ --cov=. --cov-report=xml

# Run specific test categories
ENVIRONMENT=testing python tests/test_dependencies.py       # Verify dependencies
ENVIRONMENT=testing python tests/test_db_connection.py      # Test database connection
ENVIRONMENT=testing python tests/test_sqlalchemy_models.py  # Test ORM models
ENVIRONMENT=testing python tests/test_cogs.py               # Test all cog loading
```

Note: The `ENVIRONMENT=testing` prefix ensures lazy cog loading and proper test configuration.

### Type checking
```bash
mypy .
```

### Dependency management (using uv)
```bash
# Install production dependencies only
uv pip install -e .

# Install with development tools (ruff, pytest, mypy, etc.)
uv pip install -e ".[dev]"

# Install with ML dependencies (faiss-cpu)
uv pip install -e ".[ml]"

# Add new dependency - update pyproject.toml then sync
uv pip install -e .
```

**After ANY dependency change** (adding/removing/bumping a package):

```bash
# 1. Update the lockfile (only needed if pyproject.toml changed)
uv lock

# 2. Regenerate the production install manifest (canonical command)
uv export --format requirements-txt --locked --no-dev --no-emit-project --no-hashes -o requirements.txt
```

`requirements.txt` is what production actually installs (Railway builds the
Dockerfile, which runs `pip install -r requirements.txt`). It is
production-only — dev/test/ML extras are deliberately excluded — and is
generated from `uv.lock`, never hand-edited or re-resolved against PyPI. The
CI `manifest-sync` job fails if the committed file is out of sync, so commit
`pyproject.toml`, `uv.lock`, and `requirements.txt` together.

### Database Operations
```bash
# Apply all database optimizations
python scripts/database/optimize.py

# Apply only base optimizations
python scripts/database/optimize.py --base

# Apply only additional optimizations
python scripts/database/optimize.py --additional
```

### Database Migrations

Schema changes ship as versioned SQL files in `database/schema/migrations/`
(named `YYYYMMDD[_NN]_description.sql`), applied by
`scripts/database/apply_migrations.py`. Applied migrations are tracked in the
`schema_migrations` table, so each file runs exactly once.

```bash
# Show what would be applied without running anything
python scripts/database/apply_migrations.py --dry-run

# Apply pending migrations
python scripts/database/apply_migrations.py
```

- Migrations that can't run inside a transaction or would take heavy locks
  (e.g. `CREATE INDEX CONCURRENTLY`) must be listed in `MANUAL_MIGRATIONS` in
  the script — they are recorded as applied without executing and must be run
  by hand in a maintenance window.
- The runner executes automatically on every Railway deploy via
  `railway.toml`'s `preDeployCommand`; a migration failure aborts the deploy.

### Git Hooks
```bash
# Setup pre-commit hooks (one-time)
pre-commit install

# Run all hooks manually
pre-commit run --all-files
```

## Architecture

### Core Components

1. **main.py**: Bot entry point and lifecycle management
   - `Cognita` class extends `commands.Bot` with dependency injection
   - Manages cog loading (critical vs lazy-loaded)
   - Sets up database connections with SSL and connection pooling
   - Implements startup performance tracking and resource monitoring
   - Handles command history tracking in database

2. **Cog System**: Modular feature organization in `cogs/`
   - All cogs inherit from `BaseCog` in `utils/base_cog.py`
   - Cogs that need a repository instantiate it in `__init__`, passing the bot's session factory, e.g. `self.link_repo = LinkRepository(bot.get_db_session)`
   - In **development/testing**: only `base_critical_cogs` load at startup; all others load lazily on-demand
   - In **production and staging**: all 19 registered cogs load at startup (the lazy-loading behaviour is bypassed, because slash commands must be registered before the command tree is synced)
   - `base_critical_cogs`: `owner`, `mods`, `stats`, `settings`, `interactive_help`
   - Stats functionality uses a mixin architecture — see [Statistics System](#statistics-system) below

3. **Service Container** (`utils/service_container.py`)
   - Centralized dependency injection
   - Services registered: bot, db, http_client, resource_monitor
   - Factory pattern for database sessions
   - Access via `bot.container.get("service_name")`

4. **Repository Pattern** (`utils/repositories/`)
   - Each model has its own concrete repository class (e.g. `LinkRepository`, `ReportRepository`) — there is no shared base class or factory
   - Each repository takes a session factory (`Callable[[], Awaitable[AsyncSession]]`) and acquires/closes a session per method
   - Instantiate directly with `bot.get_db_session`; repositories are exported from `utils/repositories/__init__.py`
   - Encapsulates database logic and enforces business rules

5. **Database Layer**: Three-tier database access
   - **Raw SQL**: Direct asyncpg queries via `utils.db.Database`
   - **SQLAlchemy ORM**: Models in `models/tables/` with async session management
   - **Repository Pattern**: Concrete per-model repositories in `utils/repositories/`
   - Transaction support via `async with await bot.db.transaction() as trans:` (run queries through `trans.conn.*`)

### Error Handling Architecture

The bot implements a comprehensive error handling strategy:

- **Custom Exception Hierarchy** (`utils/exceptions.py`): Specific exception types for different error categories (UserInputError, DatabaseError, ExternalServiceError, etc.)
- **Decorators**: `@handle_command_errors` for regular commands, `@handle_interaction_errors` for slash commands. Apply `@handle_interaction_errors` as the *innermost* decorator (directly above `async def`) so discord.py still reads the real parameter signatures through `functools.wraps`. All slash commands should carry it; the global net below only catches the ones that slip through.
- **Global Handlers**: Set up via `setup_global_exception_handler()` in main.py. This wires up **five** escalation paths so no error path silently drops:
  - `on_command_error` / `@bot.tree.error` — catch-all for prefix/slash commands that lack (or re-raise past) a decorator.
  - `on_error` — the event-dispatch net. discord.py's default only logs a traceback, so this override captures the live `sys.exc_info()` exception to Sentry with an `<event:...>` tag (covers listeners like `on_message`, `on_member_update`, `on_message_delete`).
  - `loop.set_exception_handler(...)` — the asyncio net for fire-and-forget tasks (`bot.loop.create_task` / `asyncio.create_task`: resource monitor, periodic cleanup, status loop, query-cache cleanup, AO3 init). Without it these only surface as asyncio's "Task exception was never retrieved" log on GC and never reach Sentry.
  - `sys.excepthook` — fatal main-thread exceptions.
- **Background Loop Errors**: Every `@tasks.loop` must have a `@<loop>.error` handler — discord.py stops a loop **permanently** after an unhandled exception (and `reconnect=True` only retries connection errors, not arbitrary ones), so without one the feature silently dies until restart. The `stats_loop` (`cogs/stats.py`) and `heartbeat_loop` (`cogs/heartbeat.py`) handlers log, `capture_exception()` to Sentry, then `restart()` after a 60s backoff (the backoff prevents a tight crash loop on a sticky fault).
- **Error Telemetry**: Handled errors are written to the `error_telemetry` table; nothing in the application reads it yet (triage SQL functions exist for manual psql use only) — real observability comes from Sentry
- **Sentry Reporting**: Unexpected errors are forwarded to Sentry from `log_error()`, the uncaught-exception hook, the `on_error`/asyncio handlers, and the loop `.error` handlers (see [Observability & Monitoring](#observability--monitoring-sentry)). These explicit `capture_exception()` calls attach the exception object, full traceback, and Discord context tags; the default `LoggingIntegration` is a secondary net — do not disable it without first wiring explicit captures for any path that relies on it (see the note in `utils/sentry_setup.py`).

### Key Design Patterns

1. **Repository Pattern**: Database access abstraction with CRUD operations, bulk operations, error handling and retries, timezone-naive datetime handling (all times stored as UTC)
2. **Dependency Injection**: Service container for loose coupling
3. **Lazy Loading**: Non-critical cogs loaded on-demand in development/testing; all cogs load at startup in production
4. **Command Pattern**: Discord.py's built-in command system
5. **Async Context Managers**: Used for database transactions, HTTP sessions, resource cleanup
6. **Type Safety**: Modern Python type hints using `|` union operator, type aliases, SQLAlchemy 2.0-style queries

## Important Implementation Notes

### Adding New Features

1. **New Cog Creation**:
   - Inherit from `BaseCog` in `utils/base_cog.py`
   - Include `async def setup(bot)` function at module level (required for cog loading)
   - Use `self.logger` for structured logging
   - If the cog needs a repository, instantiate it in `__init__`, e.g. `self.link_repo = LinkRepository(bot.get_db_session)`
   - Use `@commands.Cog.listener()` decorator for event handlers
   - Use `@commands.command()` for prefix commands or `@app_commands.command()` for slash commands
   - Follow patterns in `cogs/example_cog.py`
   - Add the new cog to `COGS` in `utils/cog_registry.py`
   - Add it to `BASE_CRITICAL_COGS` there only if required at startup

2. **New Database Model**:
   - Create model in `models/tables/` inheriting from `Base`
   - Use modern type hints: `Mapped[str]`, `Mapped[int | None]`
   - Create a concrete repository class in `utils/repositories/` accepting a session factory (`Callable[[], Awaitable[AsyncSession]]`)
   - Export the repository from `utils/repositories/__init__.py`
   - Run migrations or update schema in database

3. **Database Operations**:
   - Always use parameterized queries to prevent SQL injection
   - Use transactions for multiple related operations
   - Prefer repositories over raw queries for model operations
   - Use `bot.db` for complex queries or bulk operations (`fetch`/`fetchrow`/`fetchval` query caching is opt-in with `use_cache=False` by default; pass `use_cache=True` only when a result up to 5 minutes old is acceptable)
   - Connection pooling is automatic; don't create new connections

### Database Timestamps

All datetime values must be stored as timezone-naive UTC:
```python
# Correct
timestamp = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

# Incorrect
timestamp = datetime.datetime.now()  # Uses local timezone
```

### Bulk Operations

When inserting multiple records, always use bulk operations instead of
individual inserts:
```python
# Batch parameterized inserts
await bot.db.execute_many(query, list_of_param_tuples)

# Or bulk-copy rows into a table (fastest for large batches)
await bot.db.copy_records_to_table("table_name", records=rows, columns=cols)
```

### Error Recovery

The bot implements automatic recovery for:
- Transient database errors — only `DeadlockDetectedError` and `ConnectionDoesNotExistError` are retried (with exponential backoff, see `utils/db.py`); a hard connection failure (DB down/refused) raises `DatabaseError` immediately with no retry
- External API failures (with circuit breakers)
- Discord API rate limits

### Code Style Requirements

- **Python 3.12** features: Use `|` for unions, `match/case`, modern type hints
- **Type Hints**: Required for all functions (configured in pyproject.toml)
- **Async/Await**: All Discord and database operations must be async
- **Docstrings**: Google-style docstrings for all public functions/classes
- **Formatting**: Ruff (line length 88) configured in pyproject.toml

### Testing Practices

- Property-based testing with Hypothesis for validation functions
- Mock factories with Faker for realistic test data (tests/mock_factories.py)
- Use pytest fixtures from tests/conftest.py
- Integration tests verify database interactions work correctly
- All async tests use `@pytest.mark.asyncio` decorator
- Always run tests before committing

### Resource Management

- **HTTP Client**: Shared `HTTPClient` instance with connection pooling
- **Database Connections**: Pooled connections (min 5, max 20)
- **Resource Monitoring**: Automatic via `ResourceMonitor` with thresholds
- **Periodic Cleanup**: Background task runs every 30 minutes
- **Startup Optimization**: Parallel initialization of independent services

### Configuration

- Environment variables loaded from `.env` file
- Configuration in `config.py` with proper types
- Supports different environments: PRODUCTION, DEVELOPMENT, TESTING
- SSL certificates required for database connection (ssl-cert/)

### Deployment & Branching Strategy

The project uses a two-branch deployment strategy with Railway:

- **`staging` branch**: Development branch, deploys to staging environment on Railway
- **`production` branch**: Protected branch, deploys to production environment on Railway

**Workflow:**
1. All development work happens on `staging` (or feature branches merged into `staging`)
2. Test changes in the staging environment
3. Create a PR from `staging` → `production` when ready to release
4. After PR approval and merge, production deployment happens automatically

**Branch Protection:**
- The `production` branch is protected and requires PR reviews before merging
- Direct pushes to `production` are not allowed
- This ensures all production changes are reviewed and tested in staging first

### Statistics System

The stats module uses a mixin architecture — `stats.py` is the only loadable cog; the other files are mixins it inherits from:
- `stats_base.py`: Defines `StatsMixinBase` — a typing-only base class declaring the shared `bot`/`logger` attributes so type checkers know they exist on every mixin (no runtime behavior)
- `stats_commands.py`: Defines `StatsCommandsMixin` — owner commands for data management and comprehensive save operations — and `StatsQueriesMixin` — query commands for retrieving statistics
- `stats_listeners.py`: Defines `StatsListenersMixin` — real-time event listeners for message tracking, plus utility functions (`save_message`, `perform_comprehensive_save`)
- Only `stats.py` has a `setup()` function and is registered (as `cogs.stats`) in the cog registry
- `stats_catchup.py`: Defines `StatsCatchupMixin` — saves the messages sent while the bot was offline, in a background task after connecting (progress is kept in the `message_catchup` table)
- Messages are recorded in production and staging only; main.py unsubscribes the message listeners elsewhere

### Performance Considerations

- Startup times tracked per component for optimization analysis
- Lazy loading of non-critical cogs in development/testing
- Connection pooling for database and HTTP
- Query caching for frequently accessed data
- Materialized views for complex statistics
- Batch operations for bulk data processing

### Security Notes

- Never commit `.env` file or SSL certificates
- Sensitive credentials live in environment variables (`.env` locally, Railway env vars in deployment), validated by the Pydantic settings in `config/__init__.py`; fields listed in `_sensitive_fields` there are redacted from logs
- All database queries use parameterized statements
- Error messages sanitized before showing to users
- Permission system leverages Discord's native permissions with bot owner override
- Setup git hooks via `pre-commit install` for automated checks

### Security Scanning (CI)

`.github/workflows/security-scan.yml` runs on push/PR to `staging` and
`production`, plus a weekly schedule. It has three jobs:

- **Dependency Vulnerability Scan** (`pip-audit`) — **advisory**. Uploads
  `pip-audit-report.json`; the step uses `continue-on-error: true` so known
  advisories (including un-patchable transitive ones) don't block merges.
- **Static Security Analysis** (`bandit`) — **advisory**. Scans the repo
  (excluding `tests` and `.venv`), uploads `bandit-report.json`, and likewise
  uses step-level `continue-on-error: true` so findings don't block merges.
- **Secret Scanning** (`gitleaks`) — **hard gate**. This one *should* fail the
  build if a secret is detected. It checks out with `fetch-depth: 0` so
  gitleaks can scan full history (a shallow clone makes it error with
  "stderr is not empty").

Advisory means the check reports green and the finding lives in the uploaded
artifact for triage. To promote a scanner to a blocking gate once its findings
are at zero, remove the `continue-on-error: true` from that job's run step.
Note: job-level `continue-on-error` alone is **not** enough — it spares the
overall run but the named check still reports red, so the flag must be on the
step.

### Observability & Monitoring (Sentry)

Runtime error reporting and liveness monitoring run through
[Sentry](https://sentry.io). The integration lives in
`utils/sentry_setup.py` and is **a no-op unless `SENTRY_DSN` is set**, so local
development and the test suite are unaffected.

**Initialisation** — `init_sentry()` is called early in `main.py` (right after
logging is configured). It is gated on `SENTRY_DSN` and tags every event with
the deployment `environment` and the git SHA as the `release`. Defaults are
privacy-conservative: `send_default_pii=False` and performance tracing off
(`traces_sample_rate=0.0`, tunable via `SENTRY_TRACES_SAMPLE_RATE`).

**Error reporting** — `capture_exception()` is fired from the existing
`log_error()` choke point (so it rides on the same filter that excludes
expected errors like cooldowns/check-failures/`CognitaError`) and from the
other escalation paths wired in `setup_global_exception_handler()`: the
uncaught-exception hook, the `on_error` event-dispatch handler (listeners), and
the asyncio `loop.set_exception_handler` (fire-and-forget tasks). Background
`@tasks.loop` `.error` handlers also call it directly. A `before_send`
hook runs the event's exception value and log message through
`redact_sensitive_info()`, so secrets are scrubbed before leaving the process.
Note: `before_send` does **not** scrub stack-frame local variables — rely on
Sentry's server-side data-scrubbing for those, or set
`include_local_variables=False` if needed. Sentry's default integrations are
left enabled deliberately: the `LoggingIntegration` is a secondary net that
turns any ERROR-level log into an event, so **do not** pass `integrations=[...]`
or `default_integrations=False` without first adding explicit
`capture_exception()` calls for any path that relies on it (see the note in
`utils/sentry_setup.py`).

**Liveness heartbeat** (`cogs/heartbeat.py`) — a dead-man's-switch for the
"unreachable but not throwing errors" failure mode (hang, OOM-kill, silent
gateway disconnect). While connected, the bot sends a Sentry cron check-in
every 5 minutes (`send_heartbeat()`, monitor slug `twi-bot-heartbeat`, created
automatically on first check-in). Sentry — externally — raises a missed
check-in issue after ~15 min (interval 5 + margin 10) when they stop. Because
the alert is driven by Sentry reacting to the *absence* of a signal, it fires
even when the bot itself is dead. The cog loads in staging/production (not in
test mode, where the loop is skipped).

**Configuration & alerting** — `SENTRY_DSN` is set as a Railway env var on both
the `staging` and `production` environments (same DSN; the `environment` tag
differentiates them). Issues route to Discord via Sentry **issue-alert rules**
("a new issue is created", filtered per environment) configured in the Sentry
UI — the MCP/API does not create alert rules.

**Gotcha** — running code locally with `SENTRY_DSN` set will report uncaught
exceptions to the shared project via Sentry's default excepthook integration.
Normal local dev tags them `development` (ignored by the staging/production
alert rules), but manual test scripts that force `environment='staging'`/
`'production'` will trip the real Discord alerts. Tag throwaway test events with
a distinct environment (e.g. `local-test`).

## Database Schema

The bot uses PostgreSQL with optimized schemas including:
- Composite indexes for common query patterns
- Partial indexes for filtered queries
- Materialized views for statistics
- Full-text search indexes
- Proper foreign key constraints

Key tables:
- `messages`: Discord message tracking
- `users`, `servers`, `channels`: Discord entity tracking
- `gallery_mementos`: Gallery content management
- `creator_links`: Creator link management
- `command_history`: Command usage tracking

## External Service Integrations

The bot integrates with:
- Discord API (via discord.py)
- Google Custom Search API
- Twitter/X API
- DeviantArt
- AO3 (Archive of Our Own)
- OpenAI API (schema-search embeddings for the owner-only `ask_database` command)

All external calls use the shared HTTP client with proper timeout handling.

## Discord.py Specific Patterns

### Cog Structure with Setup Function

```python
from discord.ext import commands
from utils.base_cog import BaseCog

class MyCog(BaseCog):
    def __init__(self, bot):
        super().__init__(bot)
        # Additional initialization

    @commands.Cog.listener()
    async def on_message(self, message):
        # Event listener
        pass

async def setup(bot):
    """Required entry point for cog loading."""
    await bot.add_cog(MyCog(bot))
```

### Command Types - Prefix vs Slash

```python
# Prefix command (traditional): !commandname
@commands.command()
async def my_command(self, ctx):
    await ctx.send("Response")

# Slash command (application command): /commandname
@app_commands.command()
async def my_slash(self, interaction: discord.Interaction):
    await interaction.response.send_message("Response")
```

### Context vs Interaction

- **Context** (`ctx`): Used with prefix commands, has `.send()`, `.author`, `.guild`
- **Interaction** (`interaction`): Used with slash commands, requires `.response.send_message()` or `.followup.send()`
- Interactions must respond within 3 seconds or be deferred with `await interaction.response.defer()`

### Event Listeners in Cogs

```python
@commands.Cog.listener()
async def on_member_join(self, member):
    # Handle member join event
    self.logger.info("member_joined", member_id=member.id)
```

### UI Components (Views, Modals, Buttons)

```python
class MyView(discord.ui.View):
    @discord.ui.button(label="Click Me", style=discord.ButtonStyle.primary)
    async def button_callback(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Button clicked!")

class MyModal(discord.ui.Modal, title="Input Form"):
    name = discord.ui.TextInput(label="Name", style=discord.TextStyle.short)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.send_message(f"Hello {self.name.value}!")
```

### Intents Configuration

The bot requires `message_content` intent (configured in main.py):
```python
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
```

### Command Converters and Type Hints

Discord.py automatically converts arguments based on type hints:
```python
# Automatic conversion to Discord objects
@commands.command()
async def ban(self, ctx, member: discord.Member, reason: str = "No reason"):
    await member.ban(reason=reason)

# Supports: Member, User, TextChannel, Role, Guild, Message, etc.
# Union types allow multiple options: discord.Member | discord.User
```

## Common Patterns

### Accessing Database via Repository

```python
class MyCog(BaseCog):
    def __init__(self, bot):
        super().__init__(bot)
        self.gallery_repo = GalleryMementosRepository(bot.get_db_session)

    async def some_command(self, ctx):
        items = await self.gallery_repo.get_all()
```

### Using Database Transactions

`transaction()` yields a wrapper bound to a dedicated connection; run every query
via `trans.conn.*` so they share the transaction. Calling `self.bot.db.execute(...)`
inside the block would acquire a *separate* pooled connection and would **not** be
part of the transaction.

```python
async with await self.bot.db.transaction() as trans:
    await trans.conn.execute("INSERT INTO ...")
    await trans.conn.execute("UPDATE ...")

# Or, for a fixed list of statements, use the helper:
await self.bot.db.execute_in_transaction([
    ("INSERT INTO ... VALUES($1, $2)", (a, b)),
    ("UPDATE ... SET x = $1 WHERE id = $2", (x, id_)),
])
```

### Structured Logging

```python
self.logger.info("event_name", user_id=user.id, guild_id=guild.id)
```

### Error Handling

```python
from utils.exceptions import ValidationError
from utils.error_handling import handle_command_errors

@commands.command()
@handle_command_errors
async def my_command(self, ctx, arg: str):
    if not validate(arg):
        raise ValidationError(field="arg", message="Invalid argument")
```

## Critical Files

- `main.py`: Bot initialization and lifecycle
- `config/__init__.py`: Environment configuration with Pydantic validation
- `utils/base_cog.py`: Base class for all cogs
- `utils/repositories/`: Concrete per-model repository classes
- `utils/error_handling.py`: Global error handling setup
- `utils/service_container.py`: Dependency injection
- `models/base.py`: SQLAlchemy base configuration
- `pyproject.toml`: Dependencies and tool configuration

## Directory Structure

```
twi_bot_shard/
├── cogs/                       # Bot cogs (features)
├── config/                     # Configuration module
├── database/                   # Database files
│   ├── schema/                 # SQL schema definitions
│   ├── optimizations/          # Performance SQL
│   └── utilities/              # Utility SQL scripts
├── docs/                       # Documentation (see docs/README.md for the index)
│   ├── README.md               # Documentation index
│   ├── features.md             # Bot features and commands (user-facing)
│   ├── contributing.md         # How to contribute
│   ├── developer/              # Developer docs (getting-started, database,
│   │                           #   error-handling, environment-variables,
│   │                           #   permissions, caching, linting, testing)
│   └── operations/             # Operations docs (deployment, ci, security,
│                               #   observability)
├── models/                     # SQLAlchemy models
├── scripts/                    # Utility scripts
│   ├── database/               # DB scripts
│   ├── schema/                 # Schema scripts
│   └── development/            # Dev tools
├── tests/                      # Test suite
└── utils/                      # Utilities and helpers
```

## Documentation Navigation

- **Index**: See `docs/README.md` for the full documentation index
- **For Users**: See `docs/features.md` for commands and features
- **For Developers**: See `docs/developer/getting-started.md` to begin
- **For Operations**: See `docs/operations/` (deployment, CI, security, observability)
- **For Contributors**: See `docs/contributing.md`
