class SDVRError(Exception):
    """Base class for expected, user-facing failures."""


class SafetyError(SDVRError):
    """The requested operation would violate a read-only safety rule."""


class ImagingError(SDVRError):
    """Imaging could not be started or completed safely."""
