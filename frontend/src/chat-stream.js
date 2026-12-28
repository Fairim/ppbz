// POST SSE via XMLHttpRequest: no Fetch body/TransformStream decoding pipeline.
// A completed protocol response must not be discarded by a later transport error.
export function createChatEventParser(onEvent) {
  let buffer = '';
  let data = [];
  let done = false;

  function dispatch() {
    if (!data.length || done) return;
    const payload = data.join('\n');
    data = [];
    if (!payload) return;
    let event;
    if (payload === '[DONE]') event = { type: 'done' };
    else {
      try {
        event = JSON.parse(payload);
      } catch {
        throw new Error('Сервер прислал некорректное событие потока ответа.');
      }
    }
    if (!event || typeof event.type !== 'string') {
      throw new Error('Сервер прислал событие ответа без типа.');
    }
    // Do not catch UI callback exceptions as if they were malformed JSON.
    onEvent(event);
    if (event.type === 'done') done = true;
  }

  function line(value) {
    if (!value) dispatch();
    else if (value === 'data') data.push('');
    else if (value.startsWith('data:')) {
      const field = value.slice(5);
      data.push(field.startsWith(' ') ? field.slice(1) : field);
    }
    // SSE comments, event names and other fields are not chat payloads.
  }

  return {
    get done() { return done; },
    push(text, end = false) {
      if (done) return;
      buffer += text;
      for (;;) {
        const match = /\r\n|\r|\n/.exec(buffer);
        if (!match || (!end && match[0] === '\r' && match.index === buffer.length - 1)) break;
        const value = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index + match[0].length);
        line(value);
        if (done) return;
      }
      if (end) {
        if (buffer) line(buffer);
        buffer = '';
        dispatch();
      }
    },
  };
}

export function requestChatStream(url, body, onEvent, signal) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const parser = createChatEventParser(onEvent);
    let offset = 0;
    let settled = false;

    function finish(error) {
      if (settled) return;
      settled = true;
      signal?.removeEventListener('abort', abort);
      xhr.onprogress = xhr.onload = xhr.onerror = xhr.ontimeout = xhr.onabort = null;
      if (error) reject(error);
      else resolve();
      // Once done was received, no more body bytes are required.
      if (xhr.readyState !== 4) xhr.abort();
    }

    function abort() {
      finish(new DOMException('Запрос остановлен', 'AbortError'));
    }

    function read(end = false) {
      if (settled || xhr.status < 200 || xhr.status >= 300) return;
      try {
        const text = xhr.responseText;
        parser.push(text.slice(offset), end);
        offset = text.length;
        if (parser.done) finish();
      } catch (error) {
        finish(error);
      }
    }

    xhr.open('POST', url);
    xhr.setRequestHeader('Content-Type', 'application/json');
    xhr.setRequestHeader('Accept', 'text/event-stream');
    xhr.onprogress = () => read();
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) {
        const detail = xhr.responseText.slice(0, 200);
        const error = new Error(`Сервер ответил ${xhr.status}${detail ? ': ' + detail : ''}`);
        error.status = xhr.status;
        finish(error);
        return;
      }
      read(true);
      if (!settled) finish(new Error('Поток ответа завершился без события done.'));
    };
    xhr.onerror = () => finish(new Error('Соединение с сервером оборвалось до завершения ответа.'));
    xhr.ontimeout = () => finish(new Error('Истекло время ожидания ответа сервера.'));
    xhr.onabort = abort;
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    else xhr.send(JSON.stringify(body));
  });
}
