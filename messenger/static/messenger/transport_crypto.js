/**
 * Расшифровка сообщений на стороне клиента.
 *
 * Сервер отдаёт text / sender_name / attachment_name в виде base64( [01][12-байт nonce][ct][16-байт tag] ),
 * перешифрованных AES-256-GCM транспортным ключом. Этот ключ приходит от /api/me/.
 *
 * НАЗНАЧЕНИЕ: убрать plaintext из вкладки Network DevTools.
 * Это НЕ криптографическая защита: сам ключ доступен любому залогиненному пользователю,
 * расшифрованный текст после рендера всё равно лежит в DOM.
 */
(function (global) {
  'use strict';

  const VERSION = 0x01;
  const NONCE_LEN = 12;
  const TAG_LEN = 16;
  const MIN_BLOB = 1 + NONCE_LEN + TAG_LEN;

  let cryptoKeyPromise = null;

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function looksLikeBlob(s) {
    if (typeof s !== 'string' || s.length < 24) return false;
    return /^[A-Za-z0-9+/]+=*$/.test(s);
  }

  /**
   * Должен быть вызван страницей сразу после получения /api/me/.
   * Принимает base64-строку транспортного ключа.
   */
  function setTransportKey(b64) {
    if (!b64 || typeof b64 !== 'string') {
      cryptoKeyPromise = null;
      return;
    }
    cryptoKeyPromise = crypto.subtle.importKey(
      'raw',
      b64ToBytes(b64),
      { name: 'AES-GCM' },
      false,
      ['decrypt']
    );
  }

  function getKey() {
    if (!cryptoKeyPromise) {
      return Promise.reject(new Error(
        'MessageCrypto: транспортный ключ не установлен. ' +
        'Вызовите MessageCrypto.setTransportKey(me.transport_key) после /api/me/.'
      ));
    }
    return cryptoKeyPromise;
  }

  /** Принимает base64-блок из API. Возвращает plaintext или исходное значение, если расшифровать не удалось. */
  async function decryptText(blob) {
    if (!blob || typeof blob !== 'string') return blob;
    if (!looksLikeBlob(blob)) return blob;
    let raw;
    try { raw = b64ToBytes(blob); } catch { return blob; }
    if (raw.length < MIN_BLOB || raw[0] !== VERSION) return blob;
    const nonce = raw.slice(1, 1 + NONCE_LEN);
    const ct = raw.slice(1 + NONCE_LEN);
    try {
      const key = await getKey();
      const pt = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: nonce }, key, ct);
      return new TextDecoder('utf-8').decode(pt);
    } catch (err) {
      console.warn('decryptText failed', err);
      return blob;
    }
  }

  /** Расшифровывает text/sender_name/attachment_name у одного объекта-сообщения. */
  async function decryptMessage(msg) {
    if (!msg || typeof msg !== 'object') return msg;
    const fields = ['text', 'sender_name', 'attachment_name'];
    await Promise.all(fields.map(async (f) => {
      if (msg[f]) msg[f] = await decryptText(msg[f]);
    }));
    return msg;
  }

  /** Расшифровывает массив сообщений in-place; возвращает тот же массив. */
  async function decryptMessages(messages) {
    if (!Array.isArray(messages)) {
      if (messages && Array.isArray(messages.results)) {
        await Promise.all(messages.results.map(decryptMessage));
        return messages;
      }
      return messages;
    }
    await Promise.all(messages.map(decryptMessage));
    return messages;
  }

  global.MessageCrypto = {
    setTransportKey,
    decryptText,
    decryptMessage,
    decryptMessages,
    resetKey() { cryptoKeyPromise = null; },
  };
})(window);
