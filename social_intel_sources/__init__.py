# Package exposing intelligence sources
from .base import BaseSource
from .google_trends import GoogleTrendsOutcomeSource
from .meta_ad_library import MetaAdLibrarySource
from .rss import GoogleAlertsSource

try:
    from .apify import (
        ApifyBaseSource,
        ApifyBudgetExceededError,
        ApifyCreditGuard,
        ApifyFacebookSource,
        ApifyInstagramSource,
        ApifyMetaAdLibrarySource,
        ApifyTikTokSource,
        ApifyYouTubeSource,
    )
except ImportError:
    ApifyBaseSource = None
    ApifyBudgetExceededError = None
    ApifyCreditGuard = None
    ApifyFacebookSource = None
    ApifyInstagramSource = None
    ApifyMetaAdLibrarySource = None
    ApifyTikTokSource = None
    ApifyYouTubeSource = None

__all__ = [
    "BaseSource",
    "GoogleAlertsSource",
    "GoogleTrendsOutcomeSource",
    "MetaAdLibrarySource",
    "ApifyBaseSource",
    "ApifyBudgetExceededError",
    "ApifyCreditGuard",
    "ApifyFacebookSource",
    "ApifyInstagramSource",
    "ApifyMetaAdLibrarySource",
    "ApifyTikTokSource",
    "ApifyYouTubeSource",
]
