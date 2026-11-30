// /papers/:arxivId route (public): header and score breakdown in the page column; the chat
// (or its sign-in prompt) is a panel opened from the dock. Polls the 202 only for a
// signed-in reader, shows the metadata preview otherwise.
import { useCallback, useEffect, useState } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { AlertCircle, MessageSquare } from 'lucide-react'
import Dock from '@/components/layout/Dock'
import ErrorBoundary from '@/components/ui/ErrorBoundary'
import Spinner from '@/components/ui/Spinner'
import StatusBlock from '@/components/ui/StatusBlock'
import { usePaperScore } from '@/features/paper/api/get-paper-score'
import ChatSignInPrompt from '@/features/paper/components/ChatSignInPrompt'
import PaperHeader from '@/features/paper/components/PaperHeader'
import PaperNotFound from '@/features/paper/components/PaperNotFound'
import PaperPreview from '@/features/paper/components/PaperPreview'
import PendingScoreState from '@/features/paper/components/PendingScoreState'
import ScopedChatPanel from '@/features/paper/components/ScopedChatPanel'
import ScoreBreakdown from '@/features/paper/components/ScoreBreakdown'
import { useSession } from '@/lib/auth'
import { getUserMessage } from '@/lib/errors'
import { dockItemClass } from '@/lib/formClasses'

const CHAT_OPEN_KEY = 'arxivian-chat-open'

function storedChatOpen(): boolean {
  try {
    return localStorage.getItem(CHAT_OPEN_KEY) === '1'
  } catch {
    return false
  }
}

function SectionFallback({ title }: { title: string }) {
  return <StatusBlock icon={AlertCircle} tone="error" title={title} />
}

export default function PaperDetailPage() {
  const { arxivId = '' } = useParams<{ arxivId: string }>()
  const [search, setSearchParams] = useSearchParams()
  const chatSessionId = search.get('session')
  const setChatSession = useCallback(
    (sessionId: string | null) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          if (sessionId) next.set('session', sessionId)
          else next.delete('session')
          return next
        },
        { replace: true }
      )
    },
    [setSearchParams]
  )
  const { isSignedIn: signedIn } = useSession()
  const { data, isLoading, error, pollTimedOut, restartPolling } = usePaperScore(arxivId, {
    poll: signedIn,
  })

  const detail = data?.status === 'ready' ? data.detail : null

  // Closed by default; the last choice carries to the next paper, and a link to a thread
  // (?session=) opens it.
  const [chatOpen, setChatOpen] = useState(() => chatSessionId !== null || storedChatOpen())
  const showChat = useCallback((open: boolean) => {
    setChatOpen(open)
    try {
      localStorage.setItem(CHAT_OPEN_KEY, open ? '1' : '0')
    } catch {
      // Private mode or a blocked store: the choice lasts for this page only.
    }
  }, [])
  useEffect(() => {
    if (!chatOpen) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') showChat(false)
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [chatOpen, showChat])
  const closeChat = useCallback(() => showChat(false), [showChat])

  let body: React.ReactNode
  if (isLoading) {
    body = <Spinner />
  } else if (error?.status === 404 || error?.status === 400) {
    body = <PaperNotFound arxivId={arxivId} />
  } else if (error) {
    body = <StatusBlock icon={AlertCircle} tone="error" title={getUserMessage(error)} />
  } else if (data?.status === 'pending' && !signedIn) {
    body = <PaperPreview paper={data.paper} />
  } else if (data?.status === 'pending' || !detail) {
    body = <PendingScoreState timedOut={pollTimedOut} onRetry={restartPolling} />
  } else {
    body = (
      <>
        <div className="page-column space-y-6 py-8">
          <PaperHeader paper={detail.paper} signedIn={signedIn} state={detail.state} />
          <ErrorBoundary
            resetKey={arxivId}
            fallback={<SectionFallback title="The score breakdown failed to render" />}
          >
            <ScoreBreakdown detail={detail} />
          </ErrorBoundary>
        </div>
        {/* Stays mounted while closed so a running answer is not cut off. A sheet on small
            screens; from `xl` it overlays the right edge and the column does not move. */}
        <aside
          hidden={!chatOpen}
          className="fixed inset-x-0 bottom-0 z-50 h-[75dvh] xl:inset-x-auto xl:top-4 xl:right-4 xl:bottom-4 xl:h-auto xl:w-96"
        >
          {signedIn ? (
            <ErrorBoundary
              resetKey={arxivId}
              fallback={<SectionFallback title="The chat panel failed to render" />}
            >
              <ScopedChatPanel
                arxivId={arxivId}
                paperTitle={detail.paper.title}
                sessionId={chatSessionId}
                onSessionChange={setChatSession}
                onClose={closeChat}
              />
            </ErrorBoundary>
          ) : (
            <ChatSignInPrompt onClose={closeChat} />
          )}
        </aside>
      </>
    )
  }

  return (
    <div className="w-full">
      {body}
      <Dock>
        {detail && (
          <button
            type="button"
            aria-expanded={chatOpen}
            onClick={() => showChat(!chatOpen)}
            className={dockItemClass(chatOpen ? 'accent-on' : 'accent')}
          >
            <MessageSquare className="h-4 w-4" strokeWidth={1.5} />
            <span>
              Ask <span className="sr-only sm:not-sr-only">about this paper</span>
            </span>
          </button>
        )}
      </Dock>
    </div>
  )
}
