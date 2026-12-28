import { render } from './ChatView.render.js';
import { documentLabel, getDocuments, getHealth, getModels, streamChat } from '../api.js';
import { getSession, logout } from '../auth.js';
import AccountPanel from './AccountPanel.js';
import LoginForm from './LoginForm.js';
import { modelLabel } from '../model-names.js';
import MessageItem from './MessageItem.js';
import SourceCard from './SourceCard.js';

const STORAGE_KEY = 'rag-chat-v1';
const MODEL_KEY = 'rag-model';
const DOCUMENT_KEY = 'rag-document';
const WIDTH_KEY = 'rag-sources-width';
const SOURCES_WIDTH = 400; // по умолчанию, px; пределы — в style.css (.layout)
const MIN_SOURCES = 280;
const MIN_CHAT = 360;
const HISTORY_FOR_MODEL = 20;

const EXAMPLES = [
  'Какой размер надбавки за работу во вредных условиях?',
  'Какие документы утверждены в 2024 году?',
  'Кто отвечает за хранение документов в подразделении?',
];

function loadMessages() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? '[]');
    return Array.isArray(saved) ? saved.map((m) => ({ ...m, pending: false })) : [];
  } catch {
    return [];
  }
}

function storageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // не сохранится — не страшно
  }
}

function saveMessages(messages) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(messages));
  } catch {
    // приватный режим или квота — история просто не сохранится
  }
}

export default {
  name: 'ChatView',
  components: { LoginForm, AccountPanel, MessageItem, SourceCard },
  data: () => ({
    messages: loadMessages(),
    draft: '',
    controller: null,
    selectedIndex: null, // какое сообщение ассистента показывает панель источников
    activeSource: null,
    health: null,
    healthError: false,
    sourcesOpen: false, // на узком экране панель источников — выезжающая шторка
    examples: EXAMPLES,
    models: [],
    model: null, // выбранная модель; null — модель сервера по умолчанию
    documents: [],
    docId: '',
    documentsLoading: true,
    documentsError: false,
    sourcesWidth: Number(storageGet(WIDTH_KEY)) || SOURCES_WIDTH,
    resizing: false,
    email: null,
    user: null,
    accountOpen: false,
    loginOpen: false,
    sessionError: '',
    logoutPending: false,
  }),
  computed: {
    signedInUser() { return this.user || this.email; },
    busy() {
      return this.controller !== null;
    },
    panelMessage() {
      const idx = this.selectedIndex ?? this.lastAnswerIndex;
      return idx === null ? null : this.messages[idx];
    },
    lastAnswerIndex() {
      for (let i = this.messages.length - 1; i >= 0; i--) {
        if (this.messages[i].role === 'assistant' && this.messages[i].sources?.length) return i;
      }
      return null;
    },
    panelSources() {
      return this.panelMessage?.sources ?? [];
    },
    statusText() {
      if (this.healthError) return 'сервер недоступен';
      if (!this.health) return 'подключение…';
      const parts = [];
      if (this.health.documents != null) parts.push(`${this.health.documents} док.`);
      if (this.health.llm_model && !this.models.length) parts.push(modelLabel(this.health.llm_model));
      return parts.join(' · ') || 'онлайн';
    },
  },
  watch: {
    messages: {
      deep: true,
      handler(value) {
        if (!this.busy) saveMessages(value);
      },
    },
    model(value) {
      if (value) storageSet(MODEL_KEY, value);
    },
    docId(value) {
      storageSet(DOCUMENT_KEY, value);
    },
    sourcesWidth(value) {
      storageSet(WIDTH_KEY, String(value));
    },
  },
  async mounted() {
    this.scrollToBottom();
    getSession().then(this.setSession).catch(() => {});
    getDocuments().then(documents => {
      this.documents = documents;
      const saved = storageGet(DOCUMENT_KEY);
      this.docId = documents.some(doc => doc.doc_id === saved) ? saved : '';
    }).catch(() => {
      this.documentsError = true;
    }).finally(() => {
      this.documentsLoading = false;
    });
    try {
      this.health = await getHealth();
    } catch {
      this.healthError = true;
    }
    try {
      this.applyModels(await getModels(), storageGet(MODEL_KEY));
    } catch {
      this.models = [];
    }
  },
  methods: {
    documentLabel,
    modelLabel,
    applyModels({ default: fallback, models }, preferred) {
      this.models = models;
      this.model = models.includes(preferred) ? preferred : fallback;
    },
    openLogin() {
      this.sessionError = '';
      this.loginOpen = true;
      this.$nextTick(() => this.$refs.loginDialog.showModal());
    },
    setSession(session) {
      this.email = session.email || null;
      this.user = session.user || null;
      if (!this.user && this.accountOpen) this.$refs.accountDialog.close();
    },
    signedIn(session) {
      this.setSession(session);
      this.$refs.loginDialog.close();
    },
    openAccount() {
      this.accountOpen = true;
      this.$nextTick(() => this.$refs.accountDialog.showModal());
    },
    async signOut() {
      this.logoutPending = true;
      this.sessionError = '';
      try {
        await logout();
        this.email = null;
        this.user = null;
      } catch (error) {
        this.sessionError = error.message;
      } finally {
        this.logoutPending = false;
      }
    },
    async send(text) {
      const content = (text ?? this.draft).trim();
      if (!content || this.busy || this.documentsLoading) return;
      const docId = this.docId;
      this.draft = '';
      this.$nextTick(this.autosize);

      this.messages.push({ role: 'user', content, doc_id: docId || null });
      const history = this.messages
        .filter((m) => m.content && !m.error && (m.doc_id || '') === docId)
        .slice(-HISTORY_FOR_MODEL)
        .map(({ role, content: c }) => ({ role, content: c }));
      this.messages.push({ role: 'assistant', content: '', steps: [], sources: [], pending: true,
                          model: this.model, doc_id: docId || null });
      const answer = this.messages[this.messages.length - 1];
      this.selectedIndex = null;
      this.activeSource = null;
      this.scrollToBottom();

      this.controller = new AbortController();
      try {
        if (this.signedInUser) {
          await getSession().then(this.setSession).catch(() => {});
        }
        await streamChat(history, event => this.onEvent(answer, event), this.controller.signal, this.model, docId,
          available => {
            this.applyModels(available);
            answer.model = this.model;
          });
      } catch (err) {
        if (err.name !== 'AbortError') answer.error = `Ошибка: ${err.message}`;
        else if (!answer.content) answer.error = 'Остановлено';
      } finally {
        answer.pending = false;
        this.controller = null;
        saveMessages(this.messages);
        this.$nextTick(() => this.$refs.input?.focus());
      }
    },
    onEvent(answer, event) {
      switch (event.type) {
        case 'tool':
          answer.steps.push({ name: event.name, args: event.args ?? {} });
          break;
        case 'token':
          answer.content += event.text;
          break;
        case 'sources':
          answer.sources = event.items ?? [];
          break;
        case 'error':
          answer.error = event.message;
          break;
        default:
          break;
      }
      this.scrollToBottom();
    },
    stop() {
      this.controller?.abort();
    },
    newChat() {
      this.stop();
      this.messages = [];
      this.selectedIndex = null;
      this.activeSource = null;
      saveMessages([]);
    },
    showSources(index, n = null) {
      this.selectedIndex = index;
      this.activeSource = null;
      this.sourcesOpen = true;
      // сначала сбрасываем, затем ставим — чтобы повторный клик по той же цитате снова раскрывал карточку
      this.$nextTick(() => {
        this.activeSource = n;
      });
    },
    onKeydown(event) {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        this.send();
      }
    },
    autosize() {
      const el = this.$refs.input;
      if (!el) return;
      el.style.height = 'auto';
      el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
    },
    setSourcesWidth(px) {
      const max = window.innerWidth - MIN_CHAT;
      this.sourcesWidth = Math.round(Math.max(MIN_SOURCES, Math.min(max, px)));
    },
    startResize(event) {
      event.preventDefault();
      const handle = event.currentTarget;
      handle.setPointerCapture(event.pointerId);
      this.resizing = true;
      const right = this.$el.getBoundingClientRect().right;
      const move = (e) => this.setSourcesWidth(right - e.clientX);
      const stop = () => {
        this.resizing = false;
        handle.removeEventListener('pointermove', move);
        handle.removeEventListener('pointerup', stop);
        handle.removeEventListener('pointercancel', stop);
      };
      handle.addEventListener('pointermove', move);
      handle.addEventListener('pointerup', stop);
      handle.addEventListener('pointercancel', stop);
    },
    onResizerKey(event) {
      const step = event.shiftKey ? 80 : 20;
      if (event.key === 'ArrowLeft') this.setSourcesWidth(this.sourcesWidth + step);
      else if (event.key === 'ArrowRight') this.setSourcesWidth(this.sourcesWidth - step);
      else return;
      event.preventDefault();
    },
    scrollToBottom() {
      this.$nextTick(() => {
        const el = this.$refs.log;
        if (!el) return;
        const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 160;
        if (nearBottom || this.busy) el.scrollTop = el.scrollHeight;
      });
    },
  },
  render,
};
