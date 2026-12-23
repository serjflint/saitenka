"""Capture token origins during a CLI invocation, without retaining argument values."""

from __future__ import annotations

from contextvars import ContextVar

import cyclopts

from saitenka.app.option_evidence import RUN_FLAGS

_active: ContextVar[dict | None] = ContextVar("cli-provenance", default=None)


class DiagnosticApp(cyclopts.App):
    def __call__(self, *args, **kwargs):
        token = _active.set({})
        try:
            return super().__call__(*args, **kwargs)
        finally:
            _active.reset(token)


class DiagnosticToml(cyclopts.config.Toml):
    def __call__(self, app, commands, arguments):
        import logging
        import tomllib

        from cyclopts.exceptions import CycloptsError

        try:
            super().__call__(app, commands, arguments)
        except CycloptsError as error:
            if commands == ("doctor",):
                from saitenka.app.doctor import check_config

                if check_config().status == "fail":
                    return
            if commands not in {("uninstall",), ("uninstall-plugin",)} or not isinstance(
                error.__cause__, (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError)
            ):
                raise
            logging.getLogger(__name__).warning(
                "Cannot read configuration. Using command-line options only."
            )
            return
        if commands == ("uninstall",):
            self._require_explicit_consent(arguments)
        self._record_sources(arguments)

    @staticmethod
    def _require_explicit_consent(arguments):
        for argument in arguments:
            if argument.field_info.name == "yes":
                # Consent belongs to this invocation, even when TOML supplies other defaults.
                argument.tokens[:] = [t for t in argument.tokens if t.source == "cli"]

    def _record_sources(self, arguments):
        active = _active.get()
        if active is None:
            return
        sources = {}
        for argument in arguments:
            name = argument.field_info.name
            if name not in RUN_FLAGS:
                continue
            tokens = argument.tokens
            if not tokens:
                sources[name] = "default"
            elif all(token.source == "cli" for token in tokens):
                sources[name] = "cli"
            elif all(token.source == self.source for token in tokens):
                sources[name] = "config-file"
            else:
                sources[name] = "unknown"
        active["sources"] = tuple(sorted(sources.items()))


def current_sources() -> tuple[tuple[str, str], ...]:
    return (_active.get() or {}).get("sources", ())
