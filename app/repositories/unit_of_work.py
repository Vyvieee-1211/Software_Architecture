"""One session per use case. Writes require an explicit service-level commit."""
from sqlalchemy.exc import SQLAlchemyError

from app.repositories.concert_repo import ConcertRepository
from app.repositories.order_repo import OrderRepository
from app.repositories.order_request_repo import OrderRequestRepository
from app.repositories.payment_inbox_repo import PaymentInboxRepository
from app.repositories.payment_outbox_repo import PaymentOutboxRepository
from app.repositories.ticket_repo import TicketRepository
from app.repositories.ticket_type_repo import TicketTypeRepository
from app.repositories.transaction_repo import TransactionRepository
from app.repositories.user_repo import UserRepository
from app.repositories.waiting_room_repo import WaitingRoomRepository
from app.services.infrastructure_errors import DatabaseUnavailable


class SqlAlchemyUnitOfWork:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    def __enter__(self):
        self.session = self.session_factory()
        self.users = UserRepository(self.session)
        self.orders = OrderRepository(self.session)
        self.ticket_types = TicketTypeRepository(self.session)
        self.tickets = TicketRepository(self.session)
        self.concerts = ConcertRepository(self.session)
        self.transactions = TransactionRepository(self.session)
        self.order_requests = OrderRequestRepository(self.session)
        self.waiting_room = WaitingRoomRepository(self.session)
        self.payment_outbox = PaymentOutboxRepository(self.session)
        self.payment_inbox = PaymentInboxRepository(self.session)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            try:
                # After a successful commit rollback is a no-op.
                self.rollback()
            finally:
                self.session.close()
        except SQLAlchemyError as cleanup_error:
            # A failed rollback/close must never qualify for a transaction replay.
            raise DatabaseUnavailable() from cleanup_error

    def commit(self):
        self.session.commit()

    def savepoint(self):
        """SAVEPOINT trong transaction hiện tại. Dùng với `with`: khối ném lỗi thì chỉ
        phần việc trong khối bị huỷ (ROLLBACK TO SAVEPOINT) rồi lỗi được ném tiếp."""
        return self.session.begin_nested()

    def rollback(self):
        self.session.rollback()
