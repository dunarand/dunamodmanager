"""Lightweight domain exception types shared across core and GUI modules."""


class GameDownloadInProgressError(RuntimeError):
    """The game's download queue and its configuration are in conflicting use."""

    def __init__(self, game_domain: str = "", message: str | None = None) -> None:
        self.game_domain = game_domain
        if message is None:
            message = (
                f"Downloads are currently blocked for game '{game_domain}'"
                if game_domain
                else "Downloads are currently blocked for this game"
            )
        super().__init__(message)


__all__ = ["GameDownloadInProgressError"]
