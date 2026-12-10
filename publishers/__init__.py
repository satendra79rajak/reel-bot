"""5-Platform Syndication Package (YouTube, Facebook, Threads, Pinterest, LinkedIn)."""
from .base import BasePublisher, CircuitBreaker, PlatformAdapter, get_circuit_breaker
from .facebook import FacebookReelsPublisher
from .linkedin import LinkedInPublisher, export_linkedin_carousel_pdf
from .media_host import MediaHost
from .pinterest import PinterestPublisher
from .threads import ThreadsPublisher
from .youtube import YouTubeShortsPublisher

ALL_PUBLISHERS = {
    "youtube": YouTubeShortsPublisher(),
    "facebook": FacebookReelsPublisher(),
    "threads": ThreadsPublisher(),
    "pinterest": PinterestPublisher(),
    "linkedin": LinkedInPublisher(),
}
