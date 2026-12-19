class KeeperError(Exception):
    """Base error for expected Keeper failures."""


class ConfigError(KeeperError):
    """Settings or filesystem layout are not safe to run."""


class PathSafetyError(KeeperError):
    """A path escaped a configured root or was not a relative library path."""


class NotApproved(KeeperError):
    """A copy was requested before the proposal was approved."""


class InvalidState(KeeperError):
    """The proposal is not in the state this action requires."""


class HashMismatch(KeeperError):
    """A copy or an undo target did not match the recorded SHA-256."""


class SourceChanged(KeeperError):
    """The original file changed after the proposal was created."""


class OutputConflict(KeeperError):
    """The output path already exists and is not the verified copy."""


class ModelNotAvailable(KeeperError):
    """The selected caption model cannot run on this machine."""


class ModelMemoryError(ModelNotAvailable):
    """The model is present but does not fit in memory."""
