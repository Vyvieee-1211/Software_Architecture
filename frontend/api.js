const SESSION_KEY = 'concert.session';
const PROFILE_KEY = 'concert.profile-names';
let session = null;
let retryNotBefore = 0;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function retryAfterMs(response) {
  const header = response.headers.get('Retry-After')?.trim();
  if (!header) return undefined;
  const delay = /^\d+$/.test(header)
    ? Number(header) * 1000
    : Math.max(0, Date.parse(header) - Date.now());
  return Number.isFinite(delay) ? delay + Math.random() * 500 : undefined;
}

export function getSavedName(email) {
  try {
    const profiles = JSON.parse(localStorage.getItem(PROFILE_KEY) || '{}');
    const name = profiles?.[email.trim().toLowerCase()];
    return typeof name === 'string' ? name.trim() : '';
  } catch { return ''; }
}

export function saveName(email, name) {
  const fullName = typeof name === 'string' ? name.trim() : '';
  if (!fullName) return;
  try {
    const saved = JSON.parse(localStorage.getItem(PROFILE_KEY) || '{}');
    const profiles = saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {};
    profiles[email.trim().toLowerCase()] = fullName;
    localStorage.setItem(PROFILE_KEY, JSON.stringify(profiles));
  } catch { /* A blocked browser store must not interrupt registration. */ }
}

try {
  const saved = JSON.parse(sessionStorage.getItem(SESSION_KEY) || 'null');
  if (saved && typeof saved.token === 'string' && typeof saved.email === 'string') session = saved;
} catch {
  // The app still works for this page when browser storage is unavailable.
}

export function getSession() { return session; }

export function setSession(value) {
  session = value;
  try {
    if (value) sessionStorage.setItem(SESSION_KEY, JSON.stringify(value));
    else sessionStorage.removeItem(SESSION_KEY);
  } catch { /* Keep the current session in memory. */ }
}

export class ApiError extends Error {
  constructor(message, status = 0, code = '', retryDelayMs) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.retryAfterMs = retryDelayMs;
  }
}

const messages = {
  EmailAlreadyExists: 'Email này đã được đăng ký. Bạn hãy đăng nhập hoặc dùng email khác.',
  InvalidCredentials: 'Email hoặc mật khẩu chưa đúng.',
  InvalidToken: 'Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.',
  SaleNotOpen: 'Concert này chưa mở bán. Vui lòng quay lại vào thời gian mở bán.',
  SoldOut: 'Số vé còn lại không đủ. Vui lòng kiểm tra lại số lượng và hạng vé.',
  Forbidden: 'Bạn không có quyền thực hiện thao tác này.',
  NotFound: 'Không tìm thấy thông tin bạn yêu cầu.',
  InvalidState: 'Trạng thái đơn vé đã thay đổi nên không thể thực hiện thao tác này. Vui lòng xem lại đơn.',
  IdempotencyKeyReused: 'Yêu cầu đặt vé đã thay đổi so với lần gửi trước. Vui lòng kiểm tra lại đơn vé.',
  HoldExpired: 'Đơn giữ chỗ đã quá hạn thanh toán. Vui lòng đặt lại.',
  HoldLimitExceeded: 'Bạn đang giữ quá nhiều vé chưa thanh toán. Hãy thanh toán hoặc huỷ bớt đơn.',
  SaleClosed: 'Concert đã diễn ra, không còn nhận đặt vé.',
  RefundWindowClosed: 'Đã quá hạn hoàn tiền: chỉ huỷ được đơn đã thanh toán trước giờ diễn ít nhất 24 giờ.',
  PaymentGatewayError: 'Cổng thanh toán không phản hồi. Vui lòng thử lại sau.',
  UnsupportedPaymentProvider: 'Cổng thanh toán này hiện không khả dụng. Vui lòng chọn cổng khác.',
  WaitingRoomRequired: 'Đang trong đợt mở bán: bạn cần xếp hàng chờ tới lượt rồi mới đặt vé được.',
  RateLimited: 'Bạn thao tác quá nhanh. Vui lòng chờ vài giây rồi thử lại.',
  ServerBusy: 'Hệ thống đang quá tải. Vui lòng thử lại sau ít giây.',
  DatabaseUnavailable: 'Hệ thống đang tạm quá tải hoặc mất kết nối dữ liệu. Vui lòng thử lại sau.',
};

// Một khoá cho MỘT lần đặt vé; gửi lại đúng khoá này khi retry để server không tạo đơn trùng.
export function newIdempotencyKey() {
  if (globalThis.crypto?.randomUUID) return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

// Thử lại request gửi lại được an toàn (GET, vào waiting room, POST /orders có Idempotency-Key)
// khi server báo bận (503 + Retry-After, vd. load shedding lúc mở bán), và hai thao tác ghi đó
// cả khi mất kết nối: giãn dần
// Retry-After·2^n, tối đa 8 s, có jitter để hàng nghìn khách không cùng quay lại một lúc;
// dừng sau RETRY_DEADLINE_MS. Gửi lại cùng Idempotency-Key không tạo yêu cầu thứ hai.
const RETRY_DEADLINE_MS = 60000;
const RETRY_MAX_DELAY_MS = 8000;

async function request(path, options = {}) {
  const token = session?.token;
  const { method = 'GET', headers = {} } = options;
  // Hai thao tác ghi gửi lại được an toàn, cũng là hai request dồn đúng giây mở bán: vào waiting
  // room (mỗi khách một chỗ, gọi lại giữ chỗ cũ) và đặt vé có Idempotency-Key.
  const idempotentSubmit = method === 'POST'
    && (/^\/concerts\/\d+\/waiting-room$/.test(path)
      || (path === '/orders' && Boolean(headers['Idempotency-Key'])));
  const replayable = (method === 'GET' && path !== '/payments/webhook') || idempotentSubmit;
  const deadline = Date.now() + RETRY_DEADLINE_MS;
  for (let attempt = 1; ; attempt++) {
    let delay;
    while ((delay = retryNotBefore - Date.now()) > 0) {
      if (delay > 15000) {
        throw new ApiError(messages.DatabaseUnavailable, 503, 'DatabaseUnavailable', delay);
      }
      await sleep(delay + Math.random() * 250);
    }
    if (options.auth && session?.token !== token) {
      throw new ApiError(messages.InvalidToken, 401, 'InvalidToken');
    }
    try {
      return await requestOnce(path, options, token);
    } catch (error) {
      const busy = error.status === 503 && error.retryAfterMs !== undefined;
      // Mất kết nối: chỉ gửi lại hai thao tác ghi trên (GET báo lỗi ngay để trang không treo khi mất mạng).
      if (!busy && !(error.code === 'NetworkError' && idempotentSubmit)) throw error;
      if (busy) retryNotBefore = Math.max(retryNotBefore, Date.now() + error.retryAfterMs);
      if (!replayable || options.retry === false || (busy && error.retryAfterMs > 15000)) throw error;
      const hintMs = busy ? Math.max(error.retryAfterMs, 500) : 1000;
      const backoff = Math.min(hintMs * 2 ** (attempt - 1), RETRY_MAX_DELAY_MS) * (0.5 + Math.random() / 2);
      if (Date.now() + backoff >= deadline) throw error;
      await sleep(backoff);
    }
  }
}

async function requestOnce(path, { method = 'GET', body, auth = false, headers = {}, queueStatus }, token) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(path, {
      method,
      headers: {
        Accept: 'application/json',
        ...(body ? { 'Content-Type': 'application/json' } : {}),
        ...(auth && token ? { Authorization: `Bearer ${token}` } : {}),
        ...headers,
      },
      ...(body ? { body: JSON.stringify(body) } : {}),
      signal: controller.signal,
      cache: 'no-store',
    });
    if (response.status === 204) return null;
    let data;
    try {
      data = await response.json();
    } catch (error) {
      if (response.ok) throw error;
      data = null;
    }
    if (response.ok && data === null) throw new Error('Empty API response');
    if (!response.ok) {
      if (response.status === 401 && auth && token === session?.token) {
        setSession(null);
        window.dispatchEvent(new Event('session-expired'));
      }
      let message = messages[data?.error];
      const managementErrors = {
        'Cannot delete a concert with order history': 'Concert đã có lịch sử đặt vé nên không thể xóa.',
        'Cannot delete a ticket type with order history': 'Hạng vé đã có lịch sử đặt vé nên không thể xóa.',
        'Cannot change the price of tickets with order history': 'Không thể đổi giá hạng vé đã có đơn đặt. Bạn có thể tạo hạng vé mới.',
        'Total quantity cannot be lower than reserved tickets': 'Tổng số vé không được thấp hơn số vé đang được đặt.',
        'Administrator access required': 'Chỉ tài khoản quản trị mới được quản lý concert.',
      };
      message = managementErrors[data?.detail] || message;
      if (!message && response.status === 422) message = 'Thông tin chưa hợp lệ. Vui lòng kiểm tra các trường và số lượng vé (1–10).';
      if (!message && response.status === 401) message = auth ? 'Vui lòng đăng nhập lại để tiếp tục.' : messages.InvalidCredentials;
      if (!message && response.status === 404) message = messages.NotFound;
      if (!message && response.status === 503) message = messages.DatabaseUnavailable;
      if (!message) message = 'Không thể thực hiện yêu cầu lúc này. Vui lòng thử lại sau.';
      throw new ApiError(message, response.status, data?.error || '', retryAfterMs(response));
    }
    if (queueStatus && data.status === 'pending') data.retryAfterMs = retryAfterMs(response);
    return data;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    const message = method === 'GET'
      ? 'Không thể kết nối máy chủ. Kiểm tra kết nối và thử lại.'
      : 'Kết nối bị gián đoạn. Hãy kiểm tra kết quả trước khi gửi lại yêu cầu.';
    throw new ApiError(message, 0, 'NetworkError');
  } finally {
    clearTimeout(timeout);
  }
}

// Asynchronous Request-Reply: hỏi trạng thái yêu cầu đến khi có kết quả, giãn dần khoảng chờ.
// Thành công → trả về đơn; thất bại → ném ApiError mang mã lỗi nghiệp vụ (vd. SoldOut).
// Hết thời gian chờ → ném ApiError mã 'OrderPending': yêu cầu vẫn trong hàng đợi, KHÔNG phải lỗi.
async function waitForOrder(orderRequest, { timeoutMs = 60000 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let current = orderRequest;
  let delay = 500;
  while (current.status === 'pending') {
    const wait = Math.max(current.retryAfterMs ?? delay, retryNotBefore - Date.now());
    if (Date.now() + wait >= deadline) {
      throw new ApiError('Yêu cầu đặt vé vẫn đang được xử lý. Vui lòng xem lại trong "Đơn vé của tôi".', 202, 'OrderPending');
    }
    await sleep(wait);
    delay = Math.min(delay * 1.5, 3000);
    try {
      current = await api.orderRequest(current.id);
    } catch (error) {
      if (error.code !== 'NetworkError' && !(error.status === 503 && error.retryAfterMs !== undefined)) {
        throw error;
      }
    }
  }
  if (current.status === 'succeeded') return current.order;
  throw new ApiError(messages[current.error] || 'Không thể giữ chỗ lúc này. Vui lòng thử lại.', 409, current.error || '');
}

// Ảnh QR (SVG) của một vé đã xuất. API cần token nên không gắn thẳng vào <img src>:
// tải về dạng Blob để trang tạo object URL.
async function ticketQr(orderId, ticketId) {
  const token = session?.token;
  try {
    const response = await fetch(`/orders/${orderId}/tickets/${ticketId}/qr`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      cache: 'no-store',
    });
    if (!response.ok) throw new ApiError('Chưa tải được mã QR của vé này.', response.status, 'QrUnavailable');
    return await response.blob();
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError('Không thể kết nối máy chủ để tải mã QR.', 0, 'NetworkError');
  }
}

export const api = {
  concerts: () => request('/concerts'),
  ticketTypes: (id) => request(`/concerts/${id}/ticket-types`),
  register: (body) => request('/auth/register', { method: 'POST', body }),
  login: (body) => request('/auth/login', { method: 'POST', body }),
  me: () => request('/auth/me', { auth: true }),
  createConcert: (body) => request('/concerts', { method: 'POST', body, auth: true }),
  updateConcert: (id, body) => request(`/concerts/${id}`, { method: 'PUT', body, auth: true }),
  deleteConcert: (id) => request(`/concerts/${id}`, { method: 'DELETE', auth: true }),
  createTicket: (id, body) => request(`/concerts/${id}/ticket-types`, { method: 'POST', body, auth: true }),
  updateTicket: (id, ticketId, body) => request(`/concerts/${id}/ticket-types/${ticketId}`, { method: 'PUT', body, auth: true }),
  deleteTicket: (id, ticketId) => request(`/concerts/${id}/ticket-types/${ticketId}`, { method: 'DELETE', auth: true }),
  orders: () => request('/orders/me', { auth: true }),
  // Gửi yêu cầu giữ chỗ: server xếp hàng và trả 202 kèm trạng thái `pending`.
  createOrder: (body, idempotencyKey, waitingRoomPass) => request('/orders', {
    method: 'POST', body, auth: true, queueStatus: true, headers: {
      'Idempotency-Key': idempotencyKey,
      // Thẻ vào cửa của waiting room; chỉ bắt buộc trong đợt mở bán.
      ...(waitingRoomPass ? { 'X-Waiting-Room-Pass': waitingRoomPass } : {}),
    },
  }),
  // Virtual Waiting Room: vào hàng (gọi lại vẫn giữ chỗ cũ) và nhận vị trí / thẻ vào cửa.
  joinWaitingRoom: (concertId) => request(`/concerts/${concertId}/waiting-room`, { method: 'POST', auth: true }),
  orderRequest: (id) => request(`/orders/requests/${id}`, { auth: true, queueStatus: true, retry: false }),
  waitForOrder,
  order: (id) => request(`/orders/${id}`, { auth: true }),
  // Tạo giao dịch ở cổng thanh toán; gọi lại khi đang chờ thì server trả lại đúng giao dịch cũ.
  paymentProviders: () => request('/payments/providers'),
  // `provider`: cổng khách chọn; bỏ trống thì server dùng cổng mặc định.
  payOrder: (id, provider) => request(`/orders/${id}/pay`, { method: 'POST', auth: true, ...(provider ? { body: { provider } } : {}) }),
  orderTickets: (id) => request(`/orders/${id}/tickets`, { auth: true }),
  ticketQr,
  cancelOrder: (id) => request(`/orders/${id}`, { method: 'DELETE', auth: true }),
};
