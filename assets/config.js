// Public configuration of the subscription backend (Supabase). Both values are safe to publish:
// the anon key only works within the Row Level Security rules of the database.
// Leave them empty to run the classic single-user page without accounts.
window.PANELWATCH = {
  supabaseUrl: "",      // e.g. "https://abcdxyz.supabase.co"
  supabaseAnonKey: "",  // Project settings -> API -> anon public key
};
