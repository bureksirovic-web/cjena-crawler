import datetime
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import List

from crawler.store.base import CrawlerBlocked
from crawler.store.bipa import BipaCrawler
from crawler.store.boso import BosoCrawler
from crawler.store.branka import BrankaCrawler
from crawler.store.brodokomerc import BrodokomercCrawler
from crawler.store.bure import BureCrawler
from crawler.store.djelo_vodice import DjeloVodiceCrawler
from crawler.store.dm import DmCrawler
from crawler.store.dubrovnik import DubrovnikCrawler
from crawler.store.farmacia import FarmaciaCrawler
from crawler.store.dukat import DukatCrawler
from crawler.store.eurospin import EurospinCrawler
from crawler.store.gavranovic import GavranovicCrawler
from crawler.store.inovine import INovineCrawler
from crawler.store.jadranka_trgovina import JadrankaTrgovinaCrawler
from crawler.store.jagatic import JagaticCrawler
from crawler.store.kaufland import KauflandCrawler
from crawler.store.konzum import KonzumCrawler
from crawler.store.ktc import KtcCrawler
from crawler.store.lesnina_xxxl import LesninaXxxlCrawler
from crawler.store.lidl import LidlCrawler
from crawler.store.lorenco import LorencoCrawler
from crawler.store.metro import MetroCrawler
from crawler.store.mueller import MuellerCrawler
from crawler.store.ntl import NtlCrawler
from crawler.store.output import ChainWriter, copy_archive_info, create_archive
from crawler.store.petcentar import PetCentarCrawler
from crawler.store.pivac import PivacCrawler
from crawler.store.plodine import PlodineCrawler
from crawler.store.ribola import RibolaCrawler
from crawler.store.roto import RotoCrawler
from crawler.store.small_pharmacies import (
    BiofarmCrawler,
    DajkovicCrawler,
    ElbiCrawler,
    GalesicCrawler,
    GradjevinskaCrawler,
    KarlovacSvarcaCrawler,
    Kemig4uCrawler,
    NaturaCrawler,
    PlantakCrawler,
)
from crawler.store.spar import SparCrawler
from crawler.store.stanic import StanicCrawler
from crawler.store.stridon import StridonCrawler
from crawler.store.studenac import StudenacCrawler
from crawler.store.tisak import TisakCrawler
from crawler.store.ina import InaCrawler
from crawler.store.petrol import PetrolCrawler
from crawler.store.tommy import TommyCrawler
from crawler.store.trgocentar import TrgocentarCrawler
from crawler.store.trgovina_krk import TrgovinaKrkCrawler
from crawler.store.vrutak import VrutakCrawler
from crawler.store.vukovic import VukovicCrawler
from crawler.store.shibenik import SibenikCrawler
from crawler.store.zoocity import ZooCityCrawler
from crawler.store.zabac import ZabacCrawler
from crawler.store.auto_hrvatska import AutoHrvatskaCrawler
from crawler.store.babycenter import BabyCenterCrawler
from crawler.store.bauhaus import BauhausCrawler
from crawler.store.bigbang import BigBangCrawler
from crawler.store.cakovec import CakovecCrawler
from crawler.store.centar_tehnike import CentarTehnikeCrawler
from crawler.store.deichmann import DeichmannCrawler
from crawler.store.diabpharm import DiabpharmCrawler
from crawler.store.dvorzak import DvorzakCrawler
from crawler.store.ekupi import EkupiCrawler
from crawler.store.emmezeta import EmmezetaCrawler
from crawler.store.europa92 import Europa92Crawler
from crawler.store.gljz import GljzCrawler
from crawler.store.hgspot import HgspotCrawler
from crawler.store.hocu_knjigu import HocuKnjiguCrawler
from crawler.store.instar import InstarCrawler
from crawler.store.intersport import IntersportCrawler
from crawler.store.istarske import IstarskeCrawler
from crawler.store.jysk import JyskCrawler
from crawler.store.joukhadar import JoukhadarCrawler
from crawler.store.krapina import KrapinaCrawler
from crawler.store.krizevci import KrizevciCrawler
from crawler.store.aromatica import AromaticaCrawler
from crawler.store.links import LinksCrawler
from crawler.store.lepes import LepesCrawler
from crawler.store.ljekarna_rijeka import LjekarnaRijekaCrawler
from crawler.store.ljekarna_sb import LjekarnaSbCrawler
from crawler.store.ljekarna_sdz import LjekarnaSdzCrawler
from crawler.store.ljekarnesmz import LjekarnesmzCrawler
from crawler.store.ljekarne_srce import LjekarneSrceCrawler
from crawler.store.ljzz import LjzzCrawler
from crawler.store.mandis import MandisPharmCrawler
from crawler.store.marusic import MarusicCrawler
from crawler.store.pevex import PevexCrawler
from crawler.store.pharmad import PharmadCrawler
from crawler.store.prima_pharme import PrimaPharmeCrawler
from crawler.store.primapharme import PrimapharmeCrawler
from crawler.store.salus import SalusCrawler
from crawler.store.skolska_knjiga import SkolskaKnjigaCrawler
from crawler.store.skupnjak import SkupnjakCrawler
from crawler.store.sportvision import SportVisionCrawler
from crawler.store.talan import TalanCrawler
from crawler.store.tokic import TokicCrawler
from crawler.store.vasezdravlje import VasezdravljeCrawler
from crawler.store.vzz import VzzCrawler
from crawler.store.zadar import ZadarCrawler
from crawler.store.ljekarna_fett import FettCrawler

logger = logging.getLogger(__name__)

CRAWLERS = {
    StudenacCrawler.CHAIN: StudenacCrawler,
    SparCrawler.CHAIN: SparCrawler,
    KonzumCrawler.CHAIN: KonzumCrawler,
    PlodineCrawler.CHAIN: PlodineCrawler,
    LidlCrawler.CHAIN: LidlCrawler,
    TommyCrawler.CHAIN: TommyCrawler,
    KauflandCrawler.CHAIN: KauflandCrawler,
    EurospinCrawler.CHAIN: EurospinCrawler,
    DmCrawler.CHAIN: DmCrawler,
    KtcCrawler.CHAIN: KtcCrawler,
    MetroCrawler.CHAIN: MetroCrawler,
    TrgocentarCrawler.CHAIN: TrgocentarCrawler,
    ZabacCrawler.CHAIN: ZabacCrawler,
    VrutakCrawler.CHAIN: VrutakCrawler,
    NtlCrawler.CHAIN: NtlCrawler,
    RibolaCrawler.CHAIN: RibolaCrawler,
    RotoCrawler.CHAIN: RotoCrawler,
    TrgovinaKrkCrawler.CHAIN: TrgovinaKrkCrawler,
    BrodokomercCrawler.CHAIN: BrodokomercCrawler,
    LorencoCrawler.CHAIN: LorencoCrawler,
    BosoCrawler.CHAIN: BosoCrawler,
    JadrankaTrgovinaCrawler.CHAIN: JadrankaTrgovinaCrawler,
    GavranovicCrawler.CHAIN: GavranovicCrawler,
    BrankaCrawler.CHAIN: BrankaCrawler,
    DjeloVodiceCrawler.CHAIN: DjeloVodiceCrawler,
    BureCrawler.CHAIN: BureCrawler,
    DukatCrawler.CHAIN: DukatCrawler,
    StanicCrawler.CHAIN: StanicCrawler,
    StridonCrawler.CHAIN: StridonCrawler,
    PivacCrawler.CHAIN: PivacCrawler,
    BipaCrawler.CHAIN: BipaCrawler,
    ZooCityCrawler.CHAIN: ZooCityCrawler,
    PetCentarCrawler.CHAIN: PetCentarCrawler,
    INovineCrawler.CHAIN: INovineCrawler,
    TisakCrawler.CHAIN: TisakCrawler,
    InaCrawler.CHAIN: InaCrawler,
    PetrolCrawler.CHAIN: PetrolCrawler,
    MuellerCrawler.CHAIN: MuellerCrawler,
    # NN 101/2026 retail-coverage adapters, registered per cjena-hr#632
    # (registry follow-ups; adapters merged 2026-12-07/08, PRs #80, #82,
    # #85, #87, #89, #90 and earlier adapter PRs).
    BauhausCrawler.CHAIN: BauhausCrawler,
    BigBangCrawler.CHAIN: BigBangCrawler,
    CentarTehnikeCrawler.CHAIN: CentarTehnikeCrawler,
    EkupiCrawler.CHAIN: EkupiCrawler,
    EmmezetaCrawler.CHAIN: EmmezetaCrawler,
    GljzCrawler.CHAIN: GljzCrawler,
    HgspotCrawler.CHAIN: HgspotCrawler,
    HocuKnjiguCrawler.CHAIN: HocuKnjiguCrawler,
    InstarCrawler.CHAIN: InstarCrawler,
    IntersportCrawler.CHAIN: IntersportCrawler,
    JyskCrawler.CHAIN: JyskCrawler,
    LinksCrawler.CHAIN: LinksCrawler,
    LjekarnaSdzCrawler.CHAIN: LjekarnaSdzCrawler,
    LjekarnesmzCrawler.CHAIN: LjekarnesmzCrawler,
    LjekarneSrceCrawler.CHAIN: LjekarneSrceCrawler,
    # Ljekarne Joukhadar (incl. Avicenna), cjena-hr#966.
    JoukhadarCrawler.CHAIN: JoukhadarCrawler,
    # Mandis Pharm Ljekarne price-list adapter (bureksirovic-web/cjena-hr#970).
    MandisPharmCrawler.CHAIN: MandisPharmCrawler,
    PevexCrawler.CHAIN: PevexCrawler,
    PrimaPharmeCrawler.CHAIN: PrimaPharmeCrawler,
    SkolskaKnjigaCrawler.CHAIN: SkolskaKnjigaCrawler,
    SportVisionCrawler.CHAIN: SportVisionCrawler,
    TokicCrawler.CHAIN: TokicCrawler,
    # Merged during this registry change (PRs #93, #94, #97).
    AutoHrvatskaCrawler.CHAIN: AutoHrvatskaCrawler,
    BabyCenterCrawler.CHAIN: BabyCenterCrawler,
    DeichmannCrawler.CHAIN: DeichmannCrawler,
    # NN 101/2026 price-list adapter (bureksirovic-web/cjena-hr#542).
    LesninaXxxlCrawler.CHAIN: LesninaXxxlCrawler,
    # Europa 92 price-list adapter (bureksirovic-web/cjena-hr#539, PR
    # #111), registered per cjena-hr#663 (registry follow-up; the adapter
    # file merged with this change, "merged during this registry change"
    # pattern as above).
    Europa92Crawler.CHAIN: Europa92Crawler,
    # ZU Ljekarne Vaše zdravlje (Oktal) price-list adapter
    # (bureksirovic-web/cjena-hr#968), registered with the adapter PR
    # ("merged during this registry change" pattern as above).
    VasezdravljeCrawler.CHAIN: VasezdravljeCrawler,
    # Farmacia (Atlantic Group) price-list adapter
    # (bureksirovic-web/cjena-hr#965), registered per the chain census of
    # 2026-12-08.
    FarmaciaCrawler.CHAIN: FarmaciaCrawler,
    # Ljekarna Čakovec price-list adapter (bureksirovic-web/cjena-hr#973).
    CakovecCrawler.CHAIN: CakovecCrawler,
    # Istarske ljekarne price-list adapter (bureksirovic-web/cjena-hr#971),
    # registered per cjena-hr#663 pattern; the adapter file merges with
    # this change.
    IstarskeCrawler.CHAIN: IstarskeCrawler,
    # Ljekarne Dvoržak price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#443).
    DvorzakCrawler.CHAIN: DvorzakCrawler,
    # Ljekarne LEPEŠ pharmacy price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#448), registered per
    # cjena-hr#663 pattern; the adapter file merges with this change.
    LepesCrawler.CHAIN: LepesCrawler,
    # Ljekarne Talan price-list adapter (bureksirovic-web/necesrazbojnice-
    # crawler#449), registered per the chain census of 2026-12-11.
    TalanCrawler.CHAIN: TalanCrawler,
    # Ljekarne Skupnjak price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#445), registered per the
    # chain census of 2026-12-11.
    SkupnjakCrawler.CHAIN: SkupnjakCrawler,
    # Ljekarne Zagrebačke županije price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#430), registered with the
    # adapter file in the same change.
    LjzzCrawler.CHAIN: LjzzCrawler,
    # Ljekarne Prima Pharme price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#429), registered per the
    # chain census of 2026-12-11.
    PrimapharmeCrawler.CHAIN: PrimapharmeCrawler,
    # Ljekarna Varaždinske županije price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#431), registered with the
    # adapter file in the same change.
    VzzCrawler.CHAIN: VzzCrawler,
    # Ljekarna Zadar price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#433), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    ZadarCrawler.CHAIN: ZadarCrawler,
    # Ljekarne Jagatić price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#434), registered per the
    # chain census of 2026-12-06 with the adapter file in the same change.
    JagaticCrawler.CHAIN: JagaticCrawler,
    # Ljekarna Rijeka price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#440), registered with the
    # adapter file in the same change.
    LjekarnaRijekaCrawler.CHAIN: LjekarnaRijekaCrawler,
    # Ljekarna Fett price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#450), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    FettCrawler.CHAIN: FettCrawler,
    # Ljekarne Vuković price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#444), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    VukovicCrawler.CHAIN: VukovicCrawler,
    # Ljekarna Šibenik price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#435), registered per the
    # chain census of 2026-12-06 with the adapter file in the same change.
    SibenikCrawler.CHAIN: SibenikCrawler,
    # Ljekarna Marušić price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#447), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    MarusicCrawler.CHAIN: MarusicCrawler,
    # Ljekarna Krapinsko-zagorske županije price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#441), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    KrapinaCrawler.CHAIN: KrapinaCrawler,
    # Ljekarna Križevci / Ljekarne ŠAMUGA price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#439). One host publishes
    # both named chains (all store files carry the same OIB
    # 50560357007); registered per the chain census of 2026-12-11 with
    # the adapter file in the same change.
    KrizevciCrawler.CHAIN: KrizevciCrawler,
    # (bureksirovic-web/necesrazbojnice-crawler#436). One host publishes
    # the whole chain (ljekarnaonline.hr); registered per the chain census
    # of 2026-12-11 with the adapter file in the same change. Geocoding
    # and the staging load are deferred to #464.
    SalusCrawler.CHAIN: SalusCrawler,
    # Ljekarna Dubrovnik price-list adapter
    # the chain's lists (census owner "Ljekarna Dubrovnik"); registered
    # per the chain census of 2026-12-11 with the adapter file in the
    # same change.
    DubrovnikCrawler.CHAIN: DubrovnikCrawler,
    # Nine single-site pharmacy adapters, batched in one shared module
    # (bureksirovic-web/necesrazbojnice-crawler#453), registered per the
    # chain census of 2026-12-11 with the adapter file in the same
    # change. Geocoding and the staging load are deferred to #464.
    BiofarmCrawler.CHAIN: BiofarmCrawler,
    DajkovicCrawler.CHAIN: DajkovicCrawler,
    PlantakCrawler.CHAIN: PlantakCrawler,
    GalesicCrawler.CHAIN: GalesicCrawler,
    Kemig4uCrawler.CHAIN: Kemig4uCrawler,
    ElbiCrawler.CHAIN: ElbiCrawler,
    NaturaCrawler.CHAIN: NaturaCrawler,
    GradjevinskaCrawler.CHAIN: GradjevinskaCrawler,
    KarlovacSvarcaCrawler.CHAIN: KarlovacSvarcaCrawler,
    # (bureksirovic-web/necesrazbojnice-crawler#432). One host publishes
    # one shared XML catalogue for all outlets; registered per the chain
    # census of 2026-12-11 with the adapter file in the same change.
    LjekarnaSbCrawler.CHAIN: LjekarnaSbCrawler,
    # Ljekarne Sv. Kuzma i Damjan (Aromatica) price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#451), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    AromaticaCrawler.CHAIN: AromaticaCrawler,
    # Ljekarne Diabpharm price-list adapter
    # all retail units; registered per the chain census of 2026-12-11
    # with the adapter file, the two verified store rows in
    # enrichment/stores.csv and the measured EXPECTED counts in the same
    # change. The census's third Zagreb row (Hodlova 2) is the company's
    # registered office, not a retail unit, and fails closed (#93).
    DiabpharmCrawler.CHAIN: DiabpharmCrawler,
    # Ljekarne PharmAD price-list adapter
    # (bureksirovic-web/necesrazbojnice-crawler#442), registered per the
    # chain census of 2026-12-11 with the adapter file in the same change.
    # One shared webshop price list applies to the four census-confirmed
    # outlets (the DECISION ruling); the OSM-only Donji Laduč record is
    # excluded.
    PharmadCrawler.CHAIN: PharmadCrawler,
}


def get_chains() -> List[str]:
    """
    Get the list of retail chains from the crawlers.

    Returns:
        List of retail chain names.
    """
    return list(CRAWLERS.keys())


@dataclass
class CrawlResult:
    elapsed_time: float = 0
    n_stores: int = 0
    n_products: int = 0
    n_prices: int = 0


def crawl_chain(chain: str, date: datetime.date, path: Path) -> CrawlResult:
    """
    Crawl a specific retail chain for product/pricing data and save it.

    Args:
        chain: The name of the retail chain to crawl.
        date: The date for which to fetch the product data.
        path: The directory path where the data will be saved.
    """

    crawler_class = CRAWLERS.get(chain)
    if not crawler_class:
        raise ValueError(f"Unknown retail chain: {chain}")

    crawler = crawler_class()
    writer = ChainWriter(path)
    t0 = time()

    stores = crawler.iter_stores(date)
    try:
        while True:
            try:
                store = next(stores)
            except StopIteration:
                break
            except Exception as err:
                logger.error(
                    f"Error crawling {chain} for {date:%Y-%m-%d}, keeping the "
                    f"{writer.n_stores} store(s) before it: {err}",
                    exc_info=not isinstance(err, CrawlerBlocked),
                )
                break
            writer.add(store)
    except BaseException:
        # A writer error (or an interrupt) fails the chain and writes nothing
        writer.abort()
        raise
    finally:
        # Ends the crawler early if the loop stopped, removing its temp files
        stores.close()

    if crawler.blocked:
        logger.error(
            f"{chain} was blocked part-way through {date:%Y-%m-%d}: "
            f"keeping the {writer.n_stores} store(s) collected before the block, "
            f"this chain is incomplete"
        )

    if not writer.n_stores:
        logger.error(f"No stores imported for {chain} on {date}")
        return CrawlResult()

    writer.finish()
    t1 = time()

    return CrawlResult(
        elapsed_time=t1 - t0,
        n_stores=writer.n_stores,
        n_products=writer.n_products,
        n_prices=writer.n_prices,
    )


def crawl(
    root: Path,
    date: datetime.date | None = None,
    chains: list[str] | None = None,
    createzip: bool = True,
) -> None:
    """
    Crawl multiple retail chains for product/pricing data and save it.

    Args:
        root: The base directory path where the data will be saved.
        date: The date for which to fetch the product data. If None, uses today's date.
        chains: List of retail chain names to crawl. If None, crawls all available chains.

    Returns:
        Path to the created ZIP archive file.
    """

    if chains is None:
        chains = get_chains()

    if date is None:
        date = datetime.date.today()

    path = root / date.strftime("%Y-%m-%d")
    zip_path = root / f"{date:%Y-%m-%d}.zip"
    os.makedirs(path, exist_ok=True)

    results = {}

    t0 = time()
    for chain in chains:
        logger.info(f"Starting crawl for {chain} on {date:%Y-%m-%d}")
        r = crawl_chain(chain, date, path / chain)
        results[chain] = r
    t1 = time()

    logger.info(f"Crawled {','.join(chains)} for {date:%Y-%m-%d} in {t1 - t0:.2f}s")
    for chain, r in results.items():
        logger.info(
            f"  * {chain}: {r.n_stores} stores, {r.n_products} products, {r.n_prices} prices in {r.elapsed_time:.2f}s"
        )

    if createzip is False:
        return

    copy_archive_info(path)
    create_archive(path, zip_path)

    logger.info(f"Created archive {zip_path} with data for {date:%Y-%m-%d}")
    print(f"Archive created: {zip_path}")
