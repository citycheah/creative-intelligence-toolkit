# Package exposing intelligence sources
from .base import BaseSource
from .google_trends import GoogleTrendsOutcomeSource
from .meta_ad_library import MetaAdLibrarySource
from .rss import GoogleAlertsSource

try:
    from .apify import (
        ApifyBaseSource,
        ApifyFacebookSource,
        ApifyInstagramSource,
        ApifyTikTokSource,
        ApifyYouTubeSource,
    )
except ImportError:
    ApifyBaseSource = None
    ApifyFacebookSource = None
    ApifyInstagramSource = None
    ApifyTikTokSource = None
    ApifyYouTubeSource = None

__all__ = [
    "BaseSource",
    "GoogleAlertsSource",
    "GoogleTrendsOutcomeSource",
    "MetaAdLibrarySource",
    "ApifyBaseSource",
    "ApifyFacebookSource",
    "ApifyInstagramSource",
    "ApifyTikTokSource",
    "ApifyYouTubeSource",
]
