import logging
from abc import ABC, abstractmethod

import pandas as pd

logger = logging.getLogger(__name__)

class BaseSink(ABC):
    @abstractmethod
    def upload(self, df: pd.DataFrame) -> None:
        """
        Uploads or exports a pandas DataFrame to the sink.
        """
        pass
