from decimal import Decimal
from typing import List, Optional
from datetime import date

from pydantic import BaseModel, Field


class Product(BaseModel):
    """
    Unified product model for all stores.
    """

    product: str  # Product name
    product_id: str  # Store specific product identifier
    brand: str  # Brand name
    quantity: str  # Amount (e.g., "500g", "1L")
    unit: str  # Unit of measure (e.g., "kg", "kom")
    price: Decimal  # Current retail price
    unit_price: Decimal  # Price per unit of measure
    barcode: str  # EAN/barcode
    category: str  # Product category

    # Optional fields that appear in some stores
    best_price_30: Optional[Decimal] = None  # Lowest price in last 30 days
    special_price: Optional[Decimal] = None  # Promotional/discounted price
    # Availability flag required by NN 101/2026. None means the chain doesn't
    # publish it, so absence must not be read as "unavailable".
    available: Optional[bool] = None
    # Name of the special form of sale (akcija, rasprodaja, ...) required by
    # NN 101/2026. None means no promotion, or the chain doesn't publish it.
    special_sale_type: Optional[str] = None
    anchor_price: Optional[Decimal] = None  # Reference price (often May 2, 2025)
    anchor_price_date: Optional[str] = None  # Date of reference price
    packaging: Optional[str] = None  # Packaging information
    initial_price: Optional[Decimal] = (
        None  # Initial price for newly added products (if available)
    )
    date_added: Optional[date] = None  # When the product was added (if available)

    # Per-price provenance (issue #581): where this price was published.
    # Optional with None defaults, so adapters that publish no provenance are
    # unaffected; normalization writes an empty cell for a None value, never
    # a guess.
    source_file: Optional[str] = None  # Original published file name
    source_row: Optional[int | str] = None  # Row identifier within that file
    published_date: Optional[date] = None  # Retailer's list publication date
    source_url: Optional[str] = None  # URL the file was downloaded from

    def __str__(self):
        return f"{self.brand.title()} {self.product.title()} (EAN: {self.barcode})"


class Store(BaseModel):
    """
    Unified store model for all retailers.
    """

    chain: str  # Store chain name, lowercase ("konzum", "lidl", "spar", etc.)
    store_id: str  # Chain-specific store (location) identifier
    name: str  # Store name (e.g., "Lidl Zagreb")
    store_type: str  # Type (e.g., "supermarket", "hipermarket")
    city: str  # City location
    street_address: str  # Street address
    zipcode: str = ""  # Postal code (empty default if not available)
    # Coordinates exactly as the chain's store source publishes them (issue
    # #93). None means the source publishes no coordinate for this store; a
    # coordinate is never invented (no centroids, no interpolation). Only the
    # enrichment store map carries them today; chains whose price files carry
    # no coordinates leave these None.
    lat: Optional[float] = None  # Latitude (WGS84), None if not published
    lon: Optional[float] = None  # Longitude (WGS84), None if not published
    items: List[Product] = Field(default_factory=list)  # Products in this store

    def __str__(self):
        return f"{self.name} ({self.street_address})"
