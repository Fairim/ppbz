import { render } from './SourceCard.render.js';
import { answerFigures, openFigure } from '../figures.js';
import { renderChunk } from '../markdown.js';

export default {
  name: 'SourceCard',
  props: {
    source: { type: Object, required: true },
    active: Boolean,
  },
  data: () => ({ expanded: false }),
  computed: {
    pages() {
      const { page, page_end: end } = this.source;
      if (page == null) return '';  // документы Word: страниц нет
      return page === end ? `стр. ${page}` : `стр. ${page}–${end}`;
    },
    html() {
      return renderChunk(this.source.text);
    },
    isTable() {
      return this.source.chunk_type === 'table';
    },
    figures() {
      return answerFigures([this.source]);
    },
  },
  methods: { openFigure },
  watch: {
    active(value) {
      if (value) {
        this.expanded = true;
        this.$nextTick(() => this.$el.scrollIntoView({ behavior: 'smooth', block: 'nearest' }));
      }
    },
  },
  render,
};
