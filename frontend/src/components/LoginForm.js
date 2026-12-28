import { render } from './LoginForm.render.js';
import { login, startLogin, verifyLogin } from '../auth.js';

export default {
  emits: ['signed-in'],
  props: { admin: Boolean },
  data: () => ({ username: '', password: '', emailMode: false, email: '', code: '', challenge: '', pending: false, error: '' }),
  methods: {
    async submit() {
      if (this.pending) return;
      this.error = '';
      this.pending = true;
      try {
        if (!this.emailMode) {
          const session = await login(this.username, this.password);
          this.password = '';
          this.$emit('signed-in', session);
        } else if (this.challenge) {
          const session = await verifyLogin(this.challenge, this.code);
          this.$emit('signed-in', session);
        } else {
          const { challenge } = await startLogin(this.email);
          this.challenge = challenge;
        }
      } catch (error) {
        this.error = error.message;
      } finally {
        this.pending = false;
        if (this.challenge) this.$nextTick(() => this.$refs.code?.focus());
      }
    },
    changeEmail() {
      this.challenge = '';
      this.code = '';
      this.error = '';
      this.$nextTick(() => this.$refs.email?.focus());
    },
    toggleMode() {
      this.emailMode = !this.emailMode;
      this.challenge = '';
      this.code = '';
      this.password = '';
      this.error = '';
    },
  },
  render,
};
