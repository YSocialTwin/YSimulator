"""
Persistent start day of the simulation clients.

A client runs for ``num_days`` counted from the day it first joined. The server
restores the clock after a restart, so the first day has to be stored as well:
counting from the current day would grant the client its whole duration again.
"""

import logging
from typing import Optional

from sqlalchemy.orm import Session

from YSimulator.YServer.classes.models import ClientRun


class ClientRunStore:
    """Read and record the first day of each client in the experiment database."""

    def __init__(self, engine, restored_day: int = 1, logger: Optional[logging.Logger] = None):
        """
        Args:
            engine: SQLAlchemy engine of the experiment database
            restored_day: Simulation day the server restored at startup
            logger: Logger instance
        """
        self.engine = engine
        self.logger = logger or logging.getLogger(__name__)
        ClientRun.__table__.create(engine, checkfirst=True)
        with Session(engine) as session:
            empty = session.query(ClientRun).first() is None
        # A database with history but no record predates this table: its clients
        # are restarting ones, which joined on day 1.
        self.predates_records = empty and restored_day > 1

    def first_day(self, client_id: str, current_day: int) -> int:
        """Return the first day of ``client_id``, recording it on the first join."""
        with Session(self.engine) as session:
            run = session.get(ClientRun, client_id)
            if run is None:
                first_day = 1 if self.predates_records else current_day
                run = ClientRun(client_id=client_id, first_day=first_day)
                session.add(run)
                session.commit()
                self.logger.info(
                    f"[Server] Client {client_id} counts its days from day {first_day}"
                )
            return run.first_day
