// /settings route: account and feed profile sections.
import Dock from '@/components/layout/Dock'
import AccountSection from '@/features/profile/components/AccountSection'
import FeedProfileSection from '@/features/profile/components/FeedProfileSection'

export default function SettingsPage() {
  return (
    <div className="page-column space-y-6 py-10">
      <Dock />
      <h1 className="font-display text-3xl font-semibold text-stone-900">Settings</h1>
      <AccountSection />
      <FeedProfileSection />
    </div>
  )
}
