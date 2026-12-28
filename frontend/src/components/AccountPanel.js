import { render } from './AccountPanel.render.js';
import { changePassword, listUsers, createUser, resetPassword, deleteUser } from '../auth.js';

export default {
  props: { user: { type: Object, required: true } },
  data: () => ({
    users: [], loading: false, pending: false, error: '', notice: '',
    username: '', password: '', current: '', next: '', repeat: '', issued: null, confirm: null,
  }),
  mounted() { if (this.user.role === 'admin') this.load(); },
  methods: {
    async load() {
      this.loading = true;
      this.error = '';
      try { this.users = (await listUsers()).users; }
      catch (error) { this.error = error.message; }
      finally { this.loading = false; }
    },
    async run(action) {
      if (this.pending) return;
      this.pending = true;
      this.error = '';
      this.notice = '';
      this.issued = null;
      try { await action(); }
      catch (error) { this.error = error.message; }
      finally { this.pending = false; }
    },
    async savePassword() {
      if (this.next !== this.repeat) { this.error = 'Новые пароли не совпадают.'; return; }
      await this.run(async () => {
        await changePassword(this.current, this.next);
        this.current = this.next = this.repeat = '';
        this.notice = 'Пароль изменён. Все остальные сеансы завершены.';
      });
    },
    async addUser() {
      await this.run(async () => {
        this.issued = await createUser(this.username, this.password);
        this.username = this.password = '';
        await this.load();
      });
    },
    async confirmAction() {
      const action = this.confirm;
      if (!action) return;
      await this.run(async () => {
        if (action.kind === 'delete') {
          await deleteUser(action.user.id);
          this.notice = `Пользователь ${action.user.username} удалён. Доступ отозван.`;
        } else {
          this.issued = await resetPassword(action.user.id);
        }
        this.confirm = null;
        await this.load();
      });
    },
  },
  render,
};
