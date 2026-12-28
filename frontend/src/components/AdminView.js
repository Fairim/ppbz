import { render } from './AdminView.render.js';
import { getSession, logout } from '../auth.js';
import LoginForm from './LoginForm.js';
import AccountPanel from './AccountPanel.js';

export default {
  components: { LoginForm, AccountPanel },
  data: () => ({ user: null, email: null, loading: true, pending: false, error: '' }),
  async mounted() {
    try { this.signedIn(await getSession()); }
    catch (error) { this.error = error.message; }
    finally { this.loading = false; }
  },
  methods: {
    signedIn(session) { this.user = session.user || null; this.email = session.email || null; },
    async signOut() {
      this.pending = true;
      this.error = '';
      try { await logout(); this.user = this.email = null; }
      catch (error) { this.error = error.message; }
      finally { this.pending = false; }
    },
  },
  render,
};
