"""Error handling utilities for Cognita bot.

This module provides utilities for standardized error handling across the bot,
including decorators for command handlers and functions for error telemetry.
It also includes security-focused error handling to prevent information disclosure.
"""

import asyncio
import datetime
import functools
import json
import logging
import re
import sys
import traceback
from collections.abc import Callable, Coroutine
from re import Pattern
from typing import (
    Any,
    cast,
)

import discord
from discord.ext import commands

from utils.exceptions import (
    APIError,
    CognitaError,
    DatabaseError,
    ExternalServiceError,
    OwnerOnlyError,
    PermissionError,
    QueryError,
    ResourceAlreadyExistsError,
    ResourceNotFoundError,
    RolePermissionError,
    UserInputError,
    ValidationError,
)
from utils.permissions import AppPermissionDenied

logger = logging.getLogger("error_handling")


def _extract_command_params(interaction: discord.Interaction, command) -> dict:
    """Extract command parameters from interaction data.

    Args:
        interaction: The Discord interaction
        command: The app command object

    Returns:
        dict: Dictionary of parameter names to values
    """
    params = {}

    # Get the options from the interaction data
    options = interaction.data.get("options", [])

    # Convert options list to a dictionary
    for option in options:
        params[option["name"]] = option["value"]

    return params


def _format_app_command_parameter(param: Any) -> dict[str, Any]:
    choices = []
    for choice in getattr(param, "choices", []) or []:
        name = getattr(choice, "name", None)
        value = getattr(choice, "value", None)
        if name is None and value is None:
            continue
        choices.append({"name": name, "value": value})

    return {
        "name": getattr(param, "name", None),
        "required": getattr(param, "required", None),
        "type": str(getattr(param, "type", None)),
        "choices": choices or None,
    }


def _summarize_app_command(command: Any) -> dict[str, Any]:
    summary = {
        "name": getattr(command, "name", None),
        "qualified_name": getattr(command, "qualified_name", None),
        "type": str(getattr(command, "type", None)),
    }

    parameters = []
    for param in getattr(command, "parameters", []) or []:
        parameters.append(_format_app_command_parameter(param))
    if parameters:
        summary["parameters"] = parameters

    subcommands = []
    for sub in getattr(command, "commands", []) or []:
        subcommands.append(_summarize_app_command(sub))
    if subcommands:
        summary["subcommands"] = subcommands

    return summary


# Patterns for sensitive information that should be redacted
SENSITIVE_PATTERNS: list[Pattern] = [
    # API keys and tokens
    re.compile(
        r'(api[_-]?key|token|secret|password|auth)[=:]\s*["\'`]?([a-zA-Z0-9_\-\.]{20,})["\'`]?',
        re.IGNORECASE,
    ),
    # Discord tokens
    re.compile(r"[MN][A-Za-z\d]{23}\.[\w-]{6}\.[\w-]{27}"),
    # Database connection strings
    re.compile(r"(postgres|mysql|mongodb|redis)://[^\s]+", re.IGNORECASE),
    # IP addresses
    re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    # Email addresses
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"),
    # File paths
    re.compile(r'[A-Za-z]:\\(?:[^\\/:*?"<>|\r\n]+\\)*[^\\/:*?"<>|\r\n]*'),
    re.compile(r"(?:^|(?<=[\s(\['\"`=,]))/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+"),
    # JSON web tokens
    re.compile(r"eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}"),
]

# Error types that should have sanitized messages
SENSITIVE_ERROR_TYPES: set[type[Exception]] = {
    DatabaseError,
    QueryError,
    APIError,
    ExternalServiceError,
}


# Security levels for error messages
class ErrorSecurityLevel:
    """Security levels for error messages."""

    # Show detailed error information (for developers)
    DEBUG = 0
    # Show general error information (for trusted users)
    NORMAL = 1
    # Show minimal error information (for all users)
    SECURE = 2


def detect_sensitive_info(text: str) -> bool:
    """Detect if a string contains sensitive information.

    Args:
        text: The text to check

    Returns:
        True if sensitive information is detected, False otherwise
    """
    if not text:
        return False

    return any(pattern.search(text) for pattern in SENSITIVE_PATTERNS)


def _redact_match(match: re.Match[str]) -> str:
    """Build the redacted replacement for a single sensitive-pattern match.

    Works for every pattern in SENSITIVE_PATTERNS regardless of whether it
    defines capture groups: if the pattern captured an identifying label
    (e.g. ``api_key`` or ``postgres``), the label is kept and the value
    portion is redacted; otherwise the whole match is redacted.

    Args:
        match: The regex match to redact

    Returns:
        The replacement string for the match
    """
    label = match.group(1) if match.re.groups else None
    if label:
        return f"{label}: [REDACTED]"
    return "[REDACTED]"


# Safety cap for the redaction fixpoint loop. Convergence is normally reached
# in 1-2 passes; the cap only guards against pathological inputs.
_MAX_REDACTION_PASSES = 10


def redact_sensitive_info(text: str) -> str:
    """Redact sensitive information from a string.

    A single substitution pass can itself produce text that still matches a
    pattern (e.g. ``//a`` -> ``/[REDACTED]``, which the path pattern matches
    again), so substitution is repeated until a fixpoint is reached. This
    guarantees the result no longer triggers detect_sensitive_info() and that
    redaction is idempotent.

    Args:
        text: The text to redact

    Returns:
        The redacted text
    """
    if not text:
        return text

    redacted_text = text

    for _ in range(_MAX_REDACTION_PASSES):
        previous = redacted_text
        for pattern in SENSITIVE_PATTERNS:
            redacted_text = pattern.sub(_redact_match, redacted_text)
        if redacted_text == previous:
            break

    return redacted_text


def sanitize_error_message(
    error: Exception, security_level: int = ErrorSecurityLevel.NORMAL
) -> str:
    """Sanitize an error message to prevent information disclosure.

    Args:
        error: The exception to sanitize
        security_level: The security level to apply

    Returns:
        A sanitized error message
    """
    # Get the original error message
    error_type = type(error).__name__
    error_message = getattr(error, "message", str(error))

    # For debug level, just redact sensitive information
    if security_level == ErrorSecurityLevel.DEBUG:
        return f"{error_type}: {redact_sensitive_info(error_message)}"

    # For secure level or sensitive error types, use a generic message
    if (
        security_level == ErrorSecurityLevel.SECURE
        or type(error) in SENSITIVE_ERROR_TYPES
    ):
        return "An error occurred. Please contact an administrator if this persists."

    # For normal level, check if the message contains sensitive information
    if detect_sensitive_info(error_message):
        # If it does, use a more generic message
        return f"{error_type} error occurred. Details have been logged."
    else:
        # If not, use the original message but ensure it's not too detailed
        # Limit the message length and remove any stack traces or technical details
        sanitized_message = error_message.split("\n")[0]  # Take only the first line
        if len(sanitized_message) > 100:
            sanitized_message = sanitized_message[:97] + "..."
        return sanitized_message


def get_detailed_error_context(
    error: Exception,
    command_name: str,
    user_id: int,
    guild_id: int | None = None,
    channel_id: int | None = None,
) -> dict[str, Any]:
    """Get detailed context information for an error for internal logging.

    Args:
        error: The exception that occurred
        command_name: Name of the command that caused the error
        user_id: ID of the user who triggered the error
        guild_id: Optional guild ID where the error occurred
        channel_id: Optional channel ID where the error occurred

    Returns:
        A dictionary with detailed error context
    """
    error_type = type(error).__name__
    error_message = getattr(error, "message", str(error))

    # Create a detailed context dictionary
    context = {
        "error_type": error_type,
        "error_message": error_message,
        "command_name": command_name,
        "user_id": user_id,
        "guild_id": guild_id,
        "channel_id": channel_id,
        "timestamp": datetime.datetime.now(datetime.UTC)
        .replace(tzinfo=None)
        .isoformat(),
        "traceback": None,
    }

    # Add traceback for non-CognitaError exceptions, but exclude CommandOnCooldown
    if not isinstance(error, CognitaError) and not isinstance(
        error,
        commands.CommandOnCooldown | discord.app_commands.errors.CommandOnCooldown,
    ):
        context["traceback"] = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )

    # Add additional context from the error if available
    if hasattr(error, "context") and isinstance(error.context, dict):
        context["additional_context"] = error.context

    return context


# Error response configuration
# Maps exception types to user-friendly messages and logging levels
ERROR_RESPONSES: dict[type[Exception], dict[str, Any]] = {
    # Input validation errors
    UserInputError: {
        "message": "Invalid input: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    ValidationError: {
        "message": "Validation error: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    # External service errors
    ExternalServiceError: {
        "message": "External service error: {error.message}",
        "log_level": logging.ERROR,
        "ephemeral": True,
    },
    APIError: {
        "message": "API error: {error.message}",
        "log_level": logging.ERROR,
        "ephemeral": True,
    },
    # Permission errors
    PermissionError: {
        "message": "Permission denied: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    RolePermissionError: {
        "message": "Role permission error: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    OwnerOnlyError: {
        "message": "Owner only: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    # Resource errors
    ResourceNotFoundError: {
        "message": "Not found: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    ResourceAlreadyExistsError: {
        "message": "Already exists: {error.message}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    # Database errors
    DatabaseError: {
        "message": "Database error: {error.message}",
        "log_level": logging.ERROR,
        "ephemeral": True,
    },
    QueryError: {
        "message": "Query error: {error.message}",
        "log_level": logging.ERROR,
        "ephemeral": True,
    },
    # Discord.py built-in errors
    commands.CommandNotFound: {
        "message": "Command not found. Use /help to see available commands.",
        "log_level": logging.INFO,
        "ephemeral": True,
    },
    commands.MissingRequiredArgument: {
        "message": "Missing required argument: {error.param.name}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    commands.BadArgument: {
        "message": "Invalid argument: {error}",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    # Permission failures. These subclass CheckFailure, so they MUST be listed
    # before the generic CheckFailure entries below — get_error_response
    # returns the first isinstance match in insertion order. The {permissions}
    # placeholder is rendered by get_error_response from the exception's
    # missing_permissions list (the handlers' generic .format(error=error)
    # can't fill it).
    commands.MissingPermissions: {
        "message": "You need the following permissions to use this command: {permissions}.",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    discord.app_commands.errors.MissingPermissions: {
        "message": "You need the following permissions to use this command: {permissions}.",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    commands.CheckFailure: {
        "message": "You don't have permission to use this command.",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    commands.CommandOnCooldown: {
        "message": "This command is on cooldown. Try again in {error.retry_after:.1f} seconds.",
        "log_level": logging.INFO,
        "ephemeral": True,
    },
    discord.app_commands.errors.CommandOnCooldown: {
        "message": "Please wait {error.retry_after:.1f} seconds before using this command again.",
        "log_level": logging.WARNING,
        "ephemeral": True,
    },
    # Must precede the generic app CheckFailure entry (first isinstance match
    # wins): carries the specific denial text from utils.permissions checks.
    AppPermissionDenied: {
        "message": "{error}",
        "log_level": logging.INFO,
        "ephemeral": True,
    },
    discord.app_commands.errors.CheckFailure: {
        "message": "This command can only be used in specific channels.",
        "log_level": logging.DEBUG,
        "ephemeral": True,
    },
    commands.NoPrivateMessage: {
        "message": "This command cannot be used in private messages.",
        "log_level": logging.INFO,
        "ephemeral": True,
    },
    commands.DisabledCommand: {
        "message": "This command is currently disabled.",
        "log_level": logging.INFO,
        "ephemeral": True,
    },
    # Fallback for any CognitaError not specifically handled
    CognitaError: {
        "message": "Error: {error.message}",
        "log_level": logging.ERROR,
        "ephemeral": True,
    },
    # Fallback for any Exception not specifically handled
    Exception: {
        "message": "An unexpected error occurred. The bot administrators have been notified.",
        "log_level": logging.ERROR,
        "ephemeral": True,
    },
}


def _missing_permissions_list(error: Exception) -> str:
    """Build a human-readable permission list from a MissingPermissions error.

    Args:
        error: A commands.MissingPermissions or app_commands MissingPermissions
            exception (anything exposing ``missing_permissions``).

    Returns:
        A comma-separated, title-cased permission list (e.g. "Ban Members,
        Manage Messages"), or a generic fallback if the list is empty.
    """
    missing = getattr(error, "missing_permissions", None) or []
    formatted = ", ".join(
        perm.replace("_", " ").replace("guild", "server").title() for perm in missing
    )
    return formatted or "the required permissions"


def get_error_response(
    error: Exception, security_level: int = ErrorSecurityLevel.NORMAL
) -> dict[str, Any]:
    """Get the appropriate error response configuration for an exception.

    Args:
        error: The exception to get the response for
        security_level: The security level to apply to the error message

    Returns:
        A dictionary with response configuration
    """
    # Find the most specific error type that matches
    for error_type, response in ERROR_RESPONSES.items():
        if isinstance(error, error_type):
            # Create a copy of the response to avoid modifying the original
            response_copy = response.copy()

            # Sanitize the message template if needed
            if "message" in response_copy and (
                type(error) in SENSITIVE_ERROR_TYPES
                or detect_sensitive_info(str(error))
            ):
                # Use a sanitized message
                response_copy["message"] = sanitize_error_message(error, security_level)
                # Ensure the message is marked as already sanitized
                response_copy["sanitized"] = True

            # Render the {permissions} placeholder for MissingPermissions
            # errors here — the callers only do .format(error=error), which
            # cannot fill it. Guarded on the placeholder so a sanitized
            # replacement message is left untouched.
            if isinstance(
                error,
                commands.MissingPermissions
                | discord.app_commands.errors.MissingPermissions,
            ) and "{permissions}" in response_copy.get("message", ""):
                response_copy["message"] = response_copy["message"].format(
                    permissions=_missing_permissions_list(error)
                )

            return response_copy

    # Fallback to generic error response
    return ERROR_RESPONSES[Exception].copy()


async def track_error(
    bot,
    error_type: str,
    command_name: str,
    user_id: int,
    error_message: str,
    guild_id: int | None = None,
    channel_id: int | None = None,
) -> int:
    """Record error in database for analysis.

    Args:
        bot: The bot instance
        error_type: Type of error
        command_name: Name of the command that caused the error
        user_id: ID of the user who triggered the error
        error_message: Error message
        guild_id: Optional guild ID where the error occurred
        channel_id: Optional channel ID where the error occurred

    Returns:
        The ID of the inserted error record
    """
    try:
        return cast(
            int,
            await bot.db.fetchval(
                """
            INSERT INTO error_telemetry(
                error_type, command_name, user_id, error_message,
                guild_id, channel_id, timestamp
            )
            VALUES($1, $2, $3, $4, $5, $6, $7)
            RETURNING id
            """,
                error_type,
                command_name,
                user_id,
                str(error_message),
                guild_id,
                channel_id,
                datetime.datetime.now(datetime.UTC).replace(tzinfo=None),
            ),
        )
    except Exception as e:
        logger.error(f"Failed to record error telemetry: {e}")
        return -1


def log_error(
    error: Exception,
    command_name: str,
    user_id: int,
    log_level: int = logging.ERROR,
    additional_context: str = "",
    guild_id: int | None = None,
    channel_id: int | None = None,
) -> None:
    """Log an error with standardized format.

    Args:
        error: The exception to log
        command_name: Name of the command that caused the error
        user_id: ID of the user who triggered the error
        log_level: Logging level to use
        additional_context: Any additional context to include in the log
        guild_id: Optional guild ID where the error occurred
        channel_id: Optional channel ID where the error occurred
    """
    error_type = type(error).__name__
    error_message = getattr(error, "message", str(error))

    # Create a basic log message for standard logging
    log_message = f"{error_type} in {command_name}: {redact_sensitive_info(error_message)} | User: {user_id}"
    if additional_context:
        log_message += f" | {additional_context}"

    # Log the message at the appropriate level
    if log_level == logging.DEBUG:
        logger.debug(log_message)
    elif log_level == logging.INFO:
        logger.info(log_message)
    elif log_level == logging.WARNING:
        logger.warning(log_message)
    elif log_level == logging.ERROR:
        logger.error(log_message)
    elif log_level == logging.CRITICAL:
        logger.critical(log_message)
    else:
        logger.error(log_message)

    # For errors at WARNING level or higher, log detailed context
    if log_level >= logging.WARNING:
        # Get detailed error context
        context = get_detailed_error_context(
            error=error,
            command_name=command_name,
            user_id=user_id,
            guild_id=guild_id,
            channel_id=channel_id,
        )

        # Add additional context if provided
        if additional_context:
            context["additional_info"] = additional_context

        # Log the detailed context as JSON
        try:
            context_json = json.dumps(context, default=str)
            logger.log(log_level, f"Detailed error context: {context_json}")
        except Exception as e:
            logger.error(f"Failed to serialize error context: {e}")

    # For unexpected errors, log the full traceback (but exclude expected errors)
    if (
        isinstance(error, Exception)
        and not isinstance(error, CognitaError)
        and not isinstance(
            error,
            commands.CommandOnCooldown
            | discord.app_commands.errors.CommandOnCooldown
            | commands.CheckFailure
            | discord.app_commands.errors.CheckFailure
            | commands.CommandNotFound
            | discord.app_commands.errors.CommandNotFound,
        )
    ):
        error_details = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )
        logger.log(
            log_level, f"Traceback for {error_type} in {command_name}:\n{error_details}"
        )

        # Report genuinely unexpected errors to Sentry (no-op unless enabled).
        # Imported lazily to avoid a circular import at module load.
        from utils.sentry_setup import capture_exception as _sentry_capture

        _sentry_capture(
            error,
            command_name=command_name,
            user_id=user_id,
            guild_id=guild_id,
            channel_id=channel_id,
            additional_context=additional_context or None,
        )


def handle_command_errors[CommandT: Callable[..., Coroutine[Any, Any, Any]]](
    func: CommandT,
) -> CommandT:
    """Decorator for command handlers to standardize error handling.

    This decorator catches exceptions raised by command handlers and provides
    appropriate user feedback based on the exception type.

    Args:
        func: The command handler function to decorate

    Returns:
        The decorated function
    """

    @functools.wraps(func)
    async def wrapper(self, ctx, *args, **kwargs) -> Any:
        try:
            return await func(self, ctx, *args, **kwargs)
        except Exception as error:
            # Determine security level based on user role
            security_level = ErrorSecurityLevel.NORMAL
            if (
                hasattr(ctx, "author")
                and hasattr(ctx.author, "guild_permissions")
                and ctx.author.guild_permissions.administrator
            ):
                # Use more detailed errors for administrators
                security_level = ErrorSecurityLevel.DEBUG

            # Get the appropriate error response with security level
            response = get_error_response(error, security_level)

            # Format the error message if not already sanitized
            if response.get("sanitized", False):
                user_message = response["message"]
            else:
                try:
                    # Format the message template with the error
                    user_message = response["message"].format(error=error)

                    # Apply additional sanitization if needed
                    if detect_sensitive_info(user_message):
                        user_message = sanitize_error_message(error, security_level)
                except (KeyError, AttributeError):
                    user_message = sanitize_error_message(error, security_level)

            # Send the error message to the user
            await ctx.send(user_message)

            # Log the error with enhanced context
            log_error(
                error=error,
                command_name=func.__name__,
                user_id=ctx.author.id,
                log_level=response.get("log_level", logging.ERROR),
                guild_id=ctx.guild.id if ctx.guild else None,
                channel_id=ctx.channel.id if ctx.channel else None,
            )

            # Record error telemetry
            if hasattr(ctx, "bot"):
                await track_error(
                    ctx.bot,
                    type(error).__name__,
                    func.__name__,
                    ctx.author.id,
                    redact_sensitive_info(getattr(error, "message", str(error))),
                    ctx.guild.id if ctx.guild else None,
                    ctx.channel.id if ctx.channel else None,
                )

    return cast(CommandT, wrapper)


def handle_interaction_errors[CommandT: Callable[..., Coroutine[Any, Any, Any]]](
    func: CommandT,
) -> CommandT:
    """Decorator for application command callbacks to standardize error handling.

    This decorator catches exceptions raised by application command callbacks and provides
    appropriate user feedback based on the exception type.

    Args:
        func: The application command callback to decorate

    Returns:
        The decorated function
    """

    @functools.wraps(func)
    async def wrapper(self, interaction: discord.Interaction, *args, **kwargs) -> Any:
        try:
            return await func(self, interaction, *args, **kwargs)
        except Exception as error:
            # Determine security level based on user role
            security_level = ErrorSecurityLevel.NORMAL
            if (
                hasattr(interaction, "user")
                and hasattr(interaction.user, "guild_permissions")
                and interaction.user.guild_permissions.administrator
            ):
                # Use more detailed errors for administrators
                security_level = ErrorSecurityLevel.DEBUG

            # Get the appropriate error response with security level
            response = get_error_response(error, security_level)

            # Format the error message if not already sanitized
            if response.get("sanitized", False):
                user_message = response["message"]
            else:
                try:
                    # Format the message template with the error
                    user_message = response["message"].format(error=error)

                    # Apply additional sanitization if needed
                    if detect_sensitive_info(user_message):
                        user_message = sanitize_error_message(error, security_level)
                except (KeyError, AttributeError):
                    user_message = sanitize_error_message(error, security_level)

            # Send the error message to the user
            ephemeral = response.get("ephemeral", True)
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(user_message, ephemeral=ephemeral)
                else:
                    await interaction.response.send_message(
                        user_message, ephemeral=ephemeral
                    )
            except discord.HTTPException as e:
                # Only 10062 (Unknown interaction) is expected here: the token already
                # expired, so there is no live interaction left to deliver the error
                # reply to. That is planned fallout from an already-reported primary
                # error, not a new fault — quietly skip it. Any other delivery failure
                # is unexpected and must still escalate (the primary error, including a
                # genuine timeout, is reported separately via log_error below).
                if getattr(e, "code", None) == 10062:
                    logger.debug(f"Skipped error reply; interaction already gone: {e}")
                else:
                    logger.error(f"Failed to send error message to user: {e}")
            except Exception as e:
                logger.error(f"Failed to send error message to user: {e}")

            # Log the error with enhanced context
            log_error(
                error=error,
                command_name=func.__name__,
                user_id=interaction.user.id,
                log_level=response.get("log_level", logging.ERROR),
                guild_id=interaction.guild.id if interaction.guild else None,
                channel_id=interaction.channel.id if interaction.channel else None,
            )

            # Record error telemetry
            if hasattr(interaction, "client"):
                await track_error(
                    interaction.client,
                    type(error).__name__,
                    func.__name__,
                    interaction.user.id,
                    redact_sensitive_info(getattr(error, "message", str(error))),
                    interaction.guild.id if interaction.guild else None,
                    interaction.channel.id if interaction.channel else None,
                )

    return cast(CommandT, wrapper)


async def handle_global_command_error(ctx: commands.Context, error: Exception) -> None:
    """Global error handler for command errors.

    This function handles errors that occur during command invocation and
    provides appropriate user feedback based on the error type.

    Args:
        ctx: The command context
        error: The error that occurred
    """
    # Skip CommandNotFound errors for ! commands (admin commands)
    # to avoid false positives when people write Spanish text with exclamation marks
    if isinstance(error, commands.CommandNotFound) and ctx.message.content.startswith(
        "!"
    ):
        # Don't send error message for ! commands, just log and track
        log_error(
            error=error,
            command_name="unknown_admin_command",
            user_id=ctx.author.id,
            log_level=logging.DEBUG,  # Use DEBUG level since this is expected behavior
        )

        # Record error telemetry
        if hasattr(ctx, "bot"):
            await track_error(
                ctx.bot,
                type(error).__name__,
                "unknown_admin_command",
                ctx.author.id,
                getattr(error, "message", str(error)),
                ctx.guild.id if ctx.guild else None,
                ctx.channel.id if ctx.channel else None,
            )
        return

    # Get the appropriate error response
    response = get_error_response(error)

    # Format the error message
    try:
        user_message = response["message"].format(error=error)
    except (KeyError, AttributeError):
        user_message = str(error)

    # Send the error message to the user
    await ctx.send(user_message)

    # Log the error
    log_error(
        error=error,
        command_name=ctx.command.name if ctx.command else "unknown",
        user_id=ctx.author.id,
        log_level=response.get("log_level", logging.ERROR),
    )

    # Record error telemetry
    if hasattr(ctx, "bot"):
        await track_error(
            ctx.bot,
            type(error).__name__,
            ctx.command.name if ctx.command else "unknown",
            ctx.author.id,
            getattr(error, "message", str(error)),
            ctx.guild.id if ctx.guild else None,
            ctx.channel.id if ctx.channel else None,
        )


async def handle_global_app_command_error(
    interaction: discord.Interaction, error: Exception
) -> None:
    """Global error handler for application command errors.

    This function handles errors that occur during application command invocation and
    provides appropriate user feedback based on the exception type. It also implements
    lazy loading for commands that are not found.

    Args:
        interaction: The interaction context
        error: The error that occurred
    """
    if isinstance(error, discord.app_commands.errors.CommandSignatureMismatch):
        try:
            payload = {
                "guild_id": interaction.guild_id,
                "channel_id": getattr(interaction, "channel_id", None),
                "command": getattr(interaction.command, "qualified_name", None),
                "command_id": interaction.data.get("id")
                if isinstance(interaction.data, dict)
                else None,
                "data": interaction.data,
            }
            logger.error(
                "CommandSignatureMismatch payload: %s",
                json.dumps(payload, default=str),
            )
            command_summary = _summarize_app_command(interaction.command)
            logger.error(
                "CommandSignatureMismatch local command: %s",
                json.dumps(command_summary, default=str),
            )
            if hasattr(interaction, "client"):
                admin_group = interaction.client.tree.get_command("admin")
                if admin_group:
                    admin_summary = _summarize_app_command(admin_group)
                    logger.error(
                        "CommandSignatureMismatch local admin group: %s",
                        json.dumps(admin_summary, default=str),
                    )
        except Exception as exc:
            logger.error(
                "Failed to log CommandSignatureMismatch payload: %s",
                exc,
            )

    # Check if this is a CommandNotFound error and attempt lazy loading
    if isinstance(error, discord.app_commands.errors.CommandNotFound):
        # Extract command name from the error message
        command_name = None
        error_str = str(error)
        if "Application command '" in error_str and "' not found" in error_str:
            start = error_str.find("Application command '") + len(
                "Application command '"
            )
            end = error_str.find("' not found")
            command_name = error_str[start:end]

        if command_name and hasattr(interaction, "client"):
            # Define command to extension mapping
            command_to_extension = {
                "poll": "cogs.patreon_poll",
                "poll_list": "cogs.patreon_poll",
                "getpoll": "cogs.patreon_poll",
                "findpoll": "cogs.patreon_poll",
                "gallery": "cogs.gallery",
                "gallery_search": "cogs.gallery",
                "gallery_random": "cogs.gallery",
                "gallery_stats": "cogs.gallery",
                "links": "cogs.links_tags",
                "tags": "cogs.links_tags",
                "twi": "cogs.twi",
                "other": "cogs.other",
                "creator_links": "cogs.creator_links",
                "report": "cogs.report",
                "set_log_channel": "cogs.message_log",
                "clear_log_channel": "cogs.message_log",
            }

            extension_name = command_to_extension.get(command_name)
            if extension_name and hasattr(
                interaction.client, "load_extension_if_needed"
            ):
                logger.info(
                    f"Attempting to lazy load extension {extension_name} for command {command_name}"
                )

                try:
                    # Attempt to load the extension
                    success = await interaction.client.load_extension_if_needed(
                        extension_name
                    )

                    if success:
                        logger.info(f"Successfully loaded extension {extension_name}")

                        # Sync the command tree to register the new commands
                        try:
                            await interaction.client.tree.sync()
                            logger.info("Command tree synced after lazy loading")

                            # Try to find and execute the newly loaded command
                            command = None
                            for cmd in interaction.client.tree.get_commands():
                                if cmd.name == command_name:
                                    command = cmd
                                    break

                            if command:
                                logger.info(
                                    f"Found command {command_name}, attempting to execute it automatically"
                                )
                                try:
                                    # Try to invoke the command using the proper Discord.py method
                                    # First, try using the command's _invoke method if it exists
                                    try:
                                        if hasattr(command, "_invoke"):
                                            await command._invoke(interaction)
                                        else:
                                            raise AttributeError("No _invoke method")
                                    except (AttributeError, TypeError):
                                        # Fall back to calling the callback directly
                                        if hasattr(command, "callback"):
                                            # Try to get the cog from the command's binding or other attributes
                                            cog = None
                                            if hasattr(command, "binding"):
                                                cog = command.binding
                                            elif hasattr(command, "cog"):
                                                cog = command.cog
                                            elif hasattr(command, "_cog"):
                                                cog = command._cog

                                            if cog is not None:
                                                # Call the callback with the cog instance
                                                await command.callback(
                                                    cog,
                                                    interaction,
                                                    **_extract_command_params(
                                                        interaction, command
                                                    ),
                                                )
                                            else:
                                                # Try calling without cog (might work for some commands)
                                                await command.callback(
                                                    interaction,
                                                    **_extract_command_params(
                                                        interaction, command
                                                    ),
                                                )
                                        else:
                                            logger.warning(
                                                f"Command {command_name} has no known invocation method"
                                            )
                                            raise Exception(
                                                "No known invocation method"
                                            ) from None

                                    logger.info(
                                        f"Successfully executed command {command_name} after lazy loading"
                                    )

                                    # Don't continue with normal error handling since we've handled this case
                                    return

                                except Exception as e:
                                    logger.error(
                                        f"Failed to automatically execute command {command_name}: {e}"
                                    )
                                    # Fall back to telling the user to try again
                                    try:
                                        if interaction.response.is_done():
                                            await interaction.followup.send(
                                                f"The `/{command_name}` command has been loaded, but there was an issue executing it automatically. Please try your command again.",
                                                ephemeral=True,
                                            )
                                        else:
                                            await interaction.response.send_message(
                                                f"The `/{command_name}` command has been loaded, but there was an issue executing it automatically. Please try your command again.",
                                                ephemeral=True,
                                            )
                                    except Exception as msg_error:
                                        logger.error(
                                            f"Failed to send fallback message: {msg_error}"
                                        )
                            else:
                                logger.warning(
                                    f"Command {command_name} not found after loading and syncing"
                                )
                                # Fall back to telling the user to try again
                                try:
                                    if interaction.response.is_done():
                                        await interaction.followup.send(
                                            f"The `/{command_name}` command has been loaded. Please try your command again.",
                                            ephemeral=True,
                                        )
                                    else:
                                        await interaction.response.send_message(
                                            f"The `/{command_name}` command has been loaded. Please try your command again.",
                                            ephemeral=True,
                                        )
                                except Exception as msg_error:
                                    logger.error(
                                        f"Failed to send command not found message: {msg_error}"
                                    )

                            # Don't continue with normal error handling since we've handled this case
                            return

                        except Exception as e:
                            logger.error(
                                f"Failed to sync command tree after lazy loading: {e}"
                            )
                    else:
                        logger.warning(
                            f"Failed to load extension {extension_name} for command {command_name}"
                        )

                except Exception as e:
                    logger.error(f"Error during lazy loading of {extension_name}: {e}")

    # NOTE: CommandOnCooldown deliberately falls through to the generic path
    # below. Cooldown checks raise *before* the command callback runs, so the
    # @handle_interaction_errors decorator never sees them — this handler is
    # the only place the user can be told to wait (no duplicate is possible).
    # The ERROR_MESSAGES mapping turns it into a friendly ephemeral message,
    # and log_error() already treats cooldowns as expected (no traceback, no
    # Sentry capture).

    # Get the appropriate error response
    response = get_error_response(error)

    # Format the error message
    try:
        user_message = response["message"].format(error=error)
    except (KeyError, AttributeError):
        user_message = str(error)

    # Send the error message to the user
    ephemeral = response.get("ephemeral", True)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(user_message, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(user_message, ephemeral=ephemeral)
    except discord.HTTPException as e:
        # Only 10062 (Unknown interaction) is expected here: the token already expired,
        # so there is no live interaction left to deliver the error reply to. That is
        # planned fallout from an already-reported primary error, not a new fault —
        # quietly skip it. Any other delivery failure is unexpected and must still
        # escalate (the primary error, including a genuine timeout, is reported
        # separately via log_error below).
        if getattr(e, "code", None) == 10062:
            logger.debug(f"Skipped error reply; interaction already gone: {e}")
        else:
            logger.error(f"Failed to send error message to user: {e}")
    except Exception as e:
        logger.error(f"Failed to send error message to user: {e}")

    # Log the error
    command_name = interaction.command.name if interaction.command else "unknown"
    log_error(
        error=error,
        command_name=command_name,
        user_id=interaction.user.id,
        log_level=response.get("log_level", logging.ERROR),
    )

    # Record error telemetry
    if hasattr(interaction, "client"):
        await track_error(
            interaction.client,
            type(error).__name__,
            command_name,
            interaction.user.id,
            getattr(error, "message", str(error)),
            interaction.guild.id if interaction.guild else None,
            interaction.channel.id if interaction.channel else None,
        )


def setup_global_exception_handler(bot: commands.Bot) -> None:
    """Set up global exception handlers for the bot.

    Wires up five escalation paths so no error path silently drops:

    1. ``on_command_error`` — catch-all for prefix commands.
    2. ``@bot.tree.error`` — catch-all for application (slash) commands.
    3. ``on_error`` — the event-dispatch net for listeners (e.g. ``on_message``);
       captures the live exception to Sentry with an ``<event:...>`` tag.
    4. ``sys.excepthook`` — fatal main-thread exceptions.
    5. ``loop.set_exception_handler`` — the asyncio net for fire-and-forget tasks.

    Paths 3-5 forward to Sentry via ``capture_exception``.

    Args:
        bot: The bot instance
    """

    # Set up command error handler
    @bot.event
    async def on_command_error(ctx: commands.Context, error: Exception) -> None:
        await handle_global_command_error(ctx, error)

    # Set up app command error handler
    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction, error: Exception
    ) -> None:
        await handle_global_app_command_error(interaction, error)

    # Set up the event-dispatch error handler. discord.py calls on_error when a
    # listener (on_message, on_member_update, on_message_delete, ...) raises.
    # The default implementation only logs the traceback, so listener failures
    # reach Sentry just as a bare, traceback-less log record (via the default
    # LoggingIntegration). Overriding it lets us capture the actual exception
    # object with a full traceback and an <event:...> tag for grouping.
    @bot.event
    async def on_error(event_method: str, *args: Any, **kwargs: Any) -> None:
        exc_type, exc_value, exc_tb = sys.exc_info()
        if exc_value is None:
            # Defensive: on_error fired without an active exception.
            logger.error(f"on_error called for {event_method} with no exception")
            return

        logger.error(
            f"Unhandled exception in event {event_method}: "
            f"{type(exc_value).__name__}: {redact_sensitive_info(str(exc_value))}"
        )
        logger.error("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))

        if isinstance(exc_value, Exception):
            from utils.sentry_setup import capture_exception as _sentry_capture

            _sentry_capture(exc_value, command_name=f"<event:{event_method}>")

    # Set up global exception handler for uncaught exceptions
    def global_exception_handler(exctype, value, traceback_obj) -> None:
        logger.critical(f"Uncaught exception: {exctype.__name__}: {value}")
        logger.critical(
            "".join(traceback.format_exception(exctype, value, traceback_obj))
        )

        # Report uncaught exceptions to Sentry (no-op unless enabled). These
        # never reach log_error(), so capture them here. Limit to Exception so
        # we don't report SystemExit/KeyboardInterrupt as bugs.
        if isinstance(value, Exception):
            from utils.sentry_setup import capture_exception as _sentry_capture

            _sentry_capture(value, command_name="<uncaught>")

        sys.__excepthook__(exctype, value, traceback_obj)

    sys.excepthook = global_exception_handler

    # Set up the asyncio event-loop exception handler. This is the net for
    # fire-and-forget tasks (bot.loop.create_task / asyncio.create_task that are
    # never awaited): the resource monitor, periodic cleanup, status loop, query
    # cache cleanup, AO3 session init, etc. Without it, an exception in one of
    # those only surfaces as asyncio's default "Task exception was never
    # retrieved" log when the task is garbage-collected — it never reaches
    # Sentry, and the background work silently stops.
    def asyncio_exception_handler(
        loop: "asyncio.AbstractEventLoop", context: dict[str, Any]
    ) -> None:
        error = context.get("exception")
        message = context.get("message", "Unhandled exception in asyncio task")

        if isinstance(error, Exception):
            logger.error(
                f"Unhandled asyncio task exception: {type(error).__name__}: "
                f"{redact_sensitive_info(str(error))}"
            )
            logger.error(
                "".join(
                    traceback.format_exception(type(error), error, error.__traceback__)
                )
            )
            from utils.sentry_setup import capture_exception as _sentry_capture

            _sentry_capture(error, command_name="<asyncio-task>")
        else:
            # No exception object (e.g. a transport error reported as a message
            # only) or a BaseException we don't want to treat as a bug.
            logger.error(f"Asyncio loop error: {redact_sensitive_info(str(message))}")

    bot.loop.set_exception_handler(asyncio_exception_handler)

    logger.info("Global exception handlers set up successfully")
