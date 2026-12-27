import { useEffect, useRef, useState } from 'react'
import { API_URL } from '../App'
import { getAuthHeaders } from './notificationsApi.js'
import { Check, Clock3, ExternalLink, Plus, RefreshCw, Search, Trash2, UserRound, X } from 'lucide-react'

const mergeSkills = (...skillLists) => {
  const seen = new Set()
  return skillLists.flat().reduce((skills, value) => {
    const skill = String(value || '').trim().replace(/\s+/g, ' ')
    const key = skill.toLocaleLowerCase()
    if (skill && !seen.has(key)) {
      seen.add(key)
      skills.push(skill)
    }
    return skills
  }, [])
}

const addSkillToReview = (skills, value) => {
  const skill = String(value || '').trim().replace(/\s+/g, ' ')
  if (!skill) return { skills, addedSkill: null, error: 'Enter a skill before adding it.' }
  if (skills.some(existing => existing.toLocaleLowerCase() === skill.toLocaleLowerCase())) {
    return { skills, addedSkill: null, error: 'That skill is already in your list.' }
  }
  return { skills: [...skills, skill], addedSkill: skill, error: '' }
}

const removeSkillFromReview = (skills, skillToRemove) => (
  skills.filter(skill => skill.toLocaleLowerCase() !== skillToRemove.toLocaleLowerCase())
)

const requestProfiles = async (query = '') => {
  const params = new URLSearchParams({ limit: '50' })
  if (query.trim()) params.set('query', query.trim())
  const response = await fetch(`${API_URL}/skill-gap/candidates?${params}`, {
    headers: getAuthHeaders(),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(data.detail || data.error || `Could not load your profiles (HTTP ${response.status})`)
  return data
}

function CandidateProfileCollection({
  savedSkills = [],
  onSaveSkills,
  onSkillsUpdated,
  onProfilesChanged,
}) {
  const [profileUrls, setProfileUrls] = useState('')
  const [collectionRun, setCollectionRun] = useState(null)
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [collectionError, setCollectionError] = useState('')
  const [profiles, setProfiles] = useState([])
  const [profileTotal, setProfileTotal] = useState(0)
  const [searchQuery, setSearchQuery] = useState('')
  const [isLoadingProfiles, setIsLoadingProfiles] = useState(true)
  const [profilesError, setProfilesError] = useState('')
  const [reviewSkills, setReviewSkills] = useState(() => mergeSkills(savedSkills))
  const [manualSkillInput, setManualSkillInput] = useState('')
  const [manualSkillKeys, setManualSkillKeys] = useState(() => new Set())
  const [legacySkillKeys, setLegacySkillKeys] = useState(
    () => new Set(savedSkills.map(skill => String(skill).toLocaleLowerCase()))
  )
  const [isLoadingSkillMetadata, setIsLoadingSkillMetadata] = useState(true)
  const [extractedSkillKeys, setExtractedSkillKeys] = useState(() => new Set())
  const [skillReviewNotice, setSkillReviewNotice] = useState('')
  const [skillReviewError, setSkillReviewError] = useState('')
  const [isSavingSkills, setIsSavingSkills] = useState(false)
  const [deletingProfileId, setDeletingProfileId] = useState(null)
  const [profilePendingDelete, setProfilePendingDelete] = useState(null)
  const [profileDeleteError, setProfileDeleteError] = useState('')
  const [profileDeleteNotice, setProfileDeleteNotice] = useState('')
  const lastProcessedRunId = useRef(null)

  const loadProfiles = async (query = '') => {
    setIsLoadingProfiles(true)
    setProfilesError('')
    try {
      const data = await requestProfiles(query)
      setProfiles(data.items || [])
      setProfileTotal(data.total || 0)
    } catch (error) {
      setProfilesError(error.message || 'Could not load your stored profiles.')
    } finally {
      setIsLoadingProfiles(false)
    }
  }

  useEffect(() => {
    let isCurrent = true
    requestProfiles()
      .then((data) => {
        if (!isCurrent) return
        setProfiles(data.items || [])
        setProfileTotal(data.total || 0)
      })
      .catch((error) => {
        if (isCurrent) setProfilesError(error.message || 'Could not load your stored profiles.')
      })
      .finally(() => {
        if (isCurrent) setIsLoadingProfiles(false)
      })
    return () => { isCurrent = false }
  }, [])

  useEffect(() => {
    let isCurrent = true
    fetch(`${API_URL}/skill-gap/candidate-skills`, { headers: getAuthHeaders() })
      .then(async response => {
        const data = await response.json()
        if (!response.ok) {
          throw new Error(data.detail || data.error || `Could not load your skill review (HTTP ${response.status})`)
        }
        if (!isCurrent) return
        setReviewSkills(mergeSkills(data.skills || []))
        setManualSkillKeys(new Set(
          (data.manual_skills || []).map(skill => String(skill).toLocaleLowerCase())
        ))
        setLegacySkillKeys(new Set(
          (data.legacy_skills || []).map(skill => String(skill).toLocaleLowerCase())
        ))
      })
      .catch(error => {
        if (isCurrent) {
          setSkillReviewError(error.message || 'Could not load your saved skill origins.')
        }
      })
      .finally(() => {
        if (isCurrent) setIsLoadingSkillMetadata(false)
      })
    return () => { isCurrent = false }
  }, [])

  const runId = collectionRun?.run_id
  const runStatus = collectionRun?.status
  useEffect(() => {
    if (!runId || !['queued', 'running'].includes(runStatus)) return

    const pollRun = async () => {
      try {
        const response = await fetch(
          `${API_URL}/skill-gap/candidate-collections/${encodeURIComponent(runId)}`,
          { headers: getAuthHeaders() },
        )
        const data = await response.json()
        if (!response.ok) throw new Error(data.detail || data.error || `Could not refresh collection status (HTTP ${response.status})`)
        setCollectionRun(data)
        if (['completed', 'failed'].includes(data.status)) {
          if (lastProcessedRunId.current !== data.run_id) {
            lastProcessedRunId.current = data.run_id
            const collectedProfiles = (data.results || []).some(
              result => result.status === 'collected'
            )
            const extractedSkills = mergeSkills(
              (data.results || [])
                .filter(result => ['collected', 'already_stored'].includes(result.status))
                .flatMap(result => Array.isArray(result.candidate?.skills) ? result.candidate.skills : [])
            )
            if (extractedSkills.length) {
              setReviewSkills(current => mergeSkills(current, extractedSkills))
              setExtractedSkillKeys(current => new Set([
                ...current,
                ...extractedSkills.map(skill => skill.toLocaleLowerCase()),
              ]))
              setSkillReviewNotice(
                `${extractedSkills.length} skill${extractedSkills.length === 1 ? '' : 's'} detected. Review the list and save your accepted skills.`
              )
            } else if (data.failed_count > 0) {
              setSkillReviewNotice('Some URLs could not be processed. Your saved skills have not been changed.')
            } else {
              setSkillReviewNotice('No skills were detected. Your saved skills have not been changed; you can add skills manually.')
            }
            setSkillReviewError('')
            if (collectedProfiles) onProfilesChanged?.()
          }
          loadProfiles()
        }
      } catch (error) {
        setCollectionError(error.message || 'Could not refresh collection status.')
      }
    }

    const intervalId = window.setInterval(pollRun, 2500)
    return () => window.clearInterval(intervalId)
  }, [runId, runStatus, onProfilesChanged])

  const submitCollection = async (event) => {
    event.preventDefault()
    const urls = profileUrls.split(/[\n,]+/).map((url) => url.trim()).filter(Boolean)
    if (!urls.length) {
      setCollectionError('Enter at least one public profile URL.')
      return
    }
    if (urls.length > 50) {
      setCollectionError('Submit no more than 50 URLs at a time.')
      return
    }

    setIsSubmitting(true)
    setCollectionError('')
    try {
      const response = await fetch(`${API_URL}/skill-gap/candidates/collect`, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile_urls: urls }),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || data.error || `Could not start collection (HTTP ${response.status})`)
      setCollectionRun(data)
      setProfileUrls('')
    } catch (error) {
      setCollectionError(error.message || 'Could not start profile collection.')
    } finally {
      setIsSubmitting(false)
    }
  }

  const isRunActive = ['queued', 'running'].includes(runStatus)

  const addSkill = (event) => {
    event.preventDefault()
    const addition = addSkillToReview(reviewSkills, manualSkillInput)
    if (addition.error) {
      setSkillReviewError(addition.error)
      return
    }
    setReviewSkills(addition.skills)
    setManualSkillKeys(current => new Set([...current, addition.addedSkill.toLocaleLowerCase()]))
    setManualSkillInput('')
    setSkillReviewError('')
    setSkillReviewNotice('')
  }

  const removeSkill = (skillToRemove) => {
    const key = skillToRemove.toLocaleLowerCase()
    setReviewSkills(current => removeSkillFromReview(current, skillToRemove))
    setManualSkillKeys(current => {
      const next = new Set(current)
      next.delete(key)
      return next
    })
    setLegacySkillKeys(current => {
      const next = new Set(current)
      next.delete(key)
      return next
    })
    setExtractedSkillKeys(current => {
      const next = new Set(current)
      next.delete(key)
      return next
    })
  }

  const saveSkills = async () => {
    setIsSavingSkills(true)
    setSkillReviewError('')
    setSkillReviewNotice('')
    try {
      const saved = await onSaveSkills(
        reviewSkills,
        [...manualSkillKeys],
        [...legacySkillKeys]
      )
      setReviewSkills(mergeSkills(saved.skills))
      setManualSkillKeys(new Set(
        (saved.manual_skills || []).map(skill => String(skill).toLocaleLowerCase())
      ))
      setLegacySkillKeys(new Set(
        (saved.legacy_skills || []).map(skill => String(skill).toLocaleLowerCase())
      ))
      setExtractedSkillKeys(new Set())
      setSkillReviewNotice('Your reviewed skills have been saved to your profile.')
    } catch (error) {
      setSkillReviewError(error.message || 'Could not save your skills.')
    } finally {
      setIsSavingSkills(false)
    }
  }

  const deleteProfile = async (profile) => {
    setDeletingProfileId(profile.id)
    setProfileDeleteError('')
    setProfileDeleteNotice('')
    try {
      const response = await fetch(
        `${API_URL}/skill-gap/candidates/${encodeURIComponent(profile.id)}`,
        {
          method: 'DELETE',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({
            skills: reviewSkills,
            manual_skills: [...manualSkillKeys],
            legacy_skills: [...legacySkillKeys],
          }),
        }
      )
      if (!response.ok) {
        const data = await response.json().catch(() => ({}))
        throw new Error(data.detail || data.error || `Could not delete this profile (HTTP ${response.status})`)
      }

      const data = await response.json()
      setProfiles(current => current.filter(item => item.id !== profile.id))
      setProfileTotal(current => Math.max(0, current - 1))
      setReviewSkills(mergeSkills(data.skills || []))
      setManualSkillKeys(new Set(
        (data.manual_skills || []).map(skill => String(skill).toLocaleLowerCase())
      ))
      setLegacySkillKeys(new Set(
        (data.legacy_skills || []).map(skill => String(skill).toLocaleLowerCase())
      ))
      setExtractedSkillKeys(new Set())
      onSkillsUpdated(data)
      setProfileDeleteNotice('Collected profile deleted successfully.')
      setProfilePendingDelete(null)
      await loadProfiles(searchQuery)
    } catch (error) {
      setProfileDeleteError(error.message || 'Could not delete this profile. Please try again.')
    } finally {
      setDeletingProfileId(null)
    }
  }

  return (
    <div className="space-y-5">
      <section className="bg-white p-5 sm:p-6 rounded-xl border border-gray-200 shadow-sm" aria-labelledby="my-profile-collection-title">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 id="my-profile-collection-title" className="text-base font-bold text-gray-900">Build your profile from public work</h2>
            <p className="mt-1 max-w-2xl text-xs leading-relaxed text-gray-500">
              Submit your own public GitHub or portfolio URLs to save your skills and projects to your career profile.
            </p>
          </div>
          <span className="rounded border border-gray-200 px-2 py-1 text-[10px] font-semibold uppercase tracking-wide text-gray-500">HTTPS · Up to 50 URLs</span>
        </div>

        <form onSubmit={submitCollection} className="mt-4 space-y-3">
          <label htmlFor="my-profile-urls" className="block text-xs font-semibold text-gray-700">Your profile URLs, one per line</label>
          <textarea
            id="my-profile-urls"
            value={profileUrls}
            onChange={(event) => setProfileUrls(event.target.value)}
            rows={3}
            placeholder={'https://github.com/your-username\nhttps://your-portfolio.example'}
            className="w-full resize-y rounded-lg border border-gray-300 bg-gray-50 px-3 py-2.5 text-sm text-gray-800 placeholder:text-gray-400 focus:border-brand focus:outline-none focus:ring-2 focus:ring-brand/15"
            disabled={isSubmitting || isRunActive}
          />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-[11px] text-gray-500">LinkedIn, private pages, and pages that disallow collection are not supported.</p>
            <button
              type="submit"
              disabled={isSubmitting || isRunActive}
              className="inline-flex items-center gap-2 rounded-md bg-brand px-4 py-2 text-xs font-semibold text-white shadow-sm transition-colors hover:bg-brand-dark disabled:cursor-not-allowed disabled:opacity-50"
            >
              <RefreshCw className={`h-4 w-4 ${isSubmitting || isRunActive ? 'animate-spin' : ''}`} />
              {isSubmitting || isRunActive ? 'Collecting profile' : 'Collect my profile'}
            </button>
          </div>
        </form>

        {collectionError && <p role="alert" className="mt-3 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">{collectionError}</p>}

        {collectionRun && (
          <div className="mt-4 border-t border-gray-100 pt-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs font-semibold text-gray-800">
                {isRunActive ? <RefreshCw className="h-4 w-4 animate-spin text-brand" /> : <Clock3 className="h-4 w-4 text-gray-400" />}
                <span>Collection {collectionRun.status}</span>
                <span className="font-normal text-gray-500">{collectionRun.collected_count} saved · {collectionRun.failed_count} failed · {collectionRun.requested_count} submitted</span>
              </div>
              <span className="font-mono text-[10px] text-gray-400">{collectionRun.run_id}</span>
            </div>
            {collectionRun.results?.length > 0 && (
              <ul className="mt-3 divide-y divide-gray-100">
                {collectionRun.results.map((result, index) => (
                  <li key={`${result.source_url}-${index}`} className="flex flex-wrap items-start justify-between gap-2 py-2 text-xs">
                    <div className="min-w-0">
                      <p className="truncate font-medium text-gray-800">{result.candidate?.full_name || result.source_url}</p>
                      {result.message && <p className="mt-0.5 text-[11px] text-gray-500">{result.message}</p>}
                    </div>
                    <span className={`shrink-0 rounded px-2 py-0.5 text-[10px] font-semibold ${result.status === 'failed' ? 'bg-red-50 text-red-700' : result.status === 'collected' ? 'bg-emerald-50 text-emerald-700' : 'bg-gray-100 text-gray-600'}`}>
                      {result.status.replaceAll('_', ' ')}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </section>

      <section className="rounded-xl border border-gray-200 bg-white p-5 shadow-sm sm:p-6" aria-labelledby="review-skills-title">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 id="review-skills-title" className="text-base font-bold text-gray-900">Review and Edit Your Skills</h2>
            <p className="mt-1 max-w-2xl text-xs leading-relaxed text-gray-500">
              Review skills detected from your public profiles, remove anything inaccurate, and add skills that were not detected before saving.
              Repository evidence does not establish a particular proficiency level.
            </p>
          </div>
          <span className="rounded-full bg-blue-50 px-3 py-1 text-xs font-semibold text-brand">
            {reviewSkills.length} detected or accepted
          </span>
        </div>

        {skillReviewNotice && <p role="status" className="mt-4 rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-800">{skillReviewNotice}</p>}
        {skillReviewError && <p role="alert" className="mt-4 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">{skillReviewError}</p>}

        <form onSubmit={addSkill} className="mt-4 flex flex-col gap-2 sm:flex-row">
          <label htmlFor="manual-skill-input" className="sr-only">Enter a skill</label>
          <input
            id="manual-skill-input"
            type="text"
            value={manualSkillInput}
            onChange={event => setManualSkillInput(event.target.value)}
            placeholder="Enter a skill"
            className="min-w-0 flex-1 rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-800 outline-none focus:border-brand focus:ring-2 focus:ring-brand/15"
            disabled={isSavingSkills || isLoadingSkillMetadata}
          />
          <button
            type="submit"
            disabled={isSavingSkills || isLoadingSkillMetadata}
            className="inline-flex items-center justify-center gap-2 rounded-lg border border-brand px-4 py-2 text-sm font-semibold text-brand transition-colors hover:bg-blue-50 disabled:opacity-50"
          >
            <Plus className="h-4 w-4" /> Add Skill
          </button>
        </form>

        {reviewSkills.length ? (
          <ul className="mt-4 flex flex-wrap gap-2" aria-label="Skills to save">
            {reviewSkills.map(skill => {
              const key = skill.toLocaleLowerCase()
              const sourceLabel = manualSkillKeys.has(key)
                ? 'Added'
                : extractedSkillKeys.has(key) ? 'Detected' : 'Saved'
              return (
                <li key={key} className="inline-flex max-w-full items-center gap-1.5 rounded-full border border-blue-100 bg-blue-50 py-1 pl-3 pr-1 text-sm font-medium text-gray-800">
                  <span className="break-all">{skill}</span>
                  <span className="text-[10px] font-normal text-gray-500">{sourceLabel}</span>
                  <button
                    type="button"
                    onClick={() => removeSkill(skill)}
                    disabled={isSavingSkills}
                    className="rounded-full p-1 text-gray-500 hover:bg-red-100 hover:text-red-700 disabled:opacity-50"
                    aria-label={`Remove ${skill}`}
                    title={`Remove ${skill}`}
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </li>
              )
            })}
          </ul>
        ) : (
          <p className="mt-4 rounded-lg border border-dashed border-gray-300 bg-gray-50 px-4 py-6 text-center text-xs text-gray-500">
            No skills in your review list yet. Collect a profile or add skills above.
          </p>
        )}

        <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-gray-100 pt-4">
          <p className="text-[11px] text-gray-500">
            {isLoadingSkillMetadata
              ? 'Loading saved skill sources...'
              : 'Only the skills you save will be used for your personalized skill-gap analysis.'}
          </p>
          <button
            type="button"
            onClick={saveSkills}
            disabled={isSavingSkills || isLoadingSkillMetadata}
            className="inline-flex items-center justify-center gap-2 rounded-lg bg-brand px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition-colors hover:bg-brand-dark disabled:cursor-not-allowed disabled:opacity-50"
          >
            {isSavingSkills ? <RefreshCw className="h-4 w-4 animate-spin" /> : <Check className="h-4 w-4" />}
            {isSavingSkills ? 'Saving skills...' : 'Save My Skills'}
          </button>
        </div>
      </section>

      <section className="bg-white rounded-xl border border-gray-200 shadow-sm" aria-labelledby="my-saved-profiles-title">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-gray-100 p-4 sm:p-5">
          <div>
            <h2 id="my-saved-profiles-title" className="text-sm font-bold text-gray-900">My collected profile details</h2>
            <p className="mt-1 text-xs text-gray-500">{profileTotal} saved profile{profileTotal === 1 ? '' : 's'}</p>
          </div>
          <form onSubmit={(event) => { event.preventDefault(); loadProfiles(searchQuery) }} className="flex w-full items-center gap-2 sm:w-auto">
            <div className="relative min-w-0 flex-1 sm:w-64">
              <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-400" />
              <input
                type="search"
                value={searchQuery}
                onChange={(event) => setSearchQuery(event.target.value)}
                placeholder="Search skills or headline"
                className="w-full rounded-md border border-gray-300 py-2 pl-9 pr-3 text-xs outline-none focus:border-brand focus:ring-2 focus:ring-brand/15"
              />
            </div>
            <button type="submit" disabled={isLoadingProfiles} className="rounded-md border border-gray-300 p-2 text-gray-600 hover:bg-gray-50 disabled:opacity-50" title="Search my profiles" aria-label="Search my profiles">
              <Search className="h-4 w-4" />
            </button>
            <button type="button" onClick={() => loadProfiles(searchQuery)} disabled={isLoadingProfiles} className="rounded-md border border-gray-300 p-2 text-gray-600 hover:bg-gray-50 disabled:opacity-50" title="Refresh my profiles" aria-label="Refresh my profiles">
              <RefreshCw className={`h-4 w-4 ${isLoadingProfiles ? 'animate-spin' : ''}`} />
            </button>
          </form>
        </div>

        {profilesError && <p role="alert" className="m-4 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">{profilesError}</p>}
        {profileDeleteError && !profilePendingDelete && <p role="alert" className="mx-4 mt-4 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700 sm:mx-5">{profileDeleteError}</p>}
        {profileDeleteNotice && <p role="status" className="mx-4 mt-4 rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-800 sm:mx-5">{profileDeleteNotice}</p>}
        {profilePendingDelete && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/40 p-4" role="presentation">
            <div
              role="alertdialog"
              aria-modal="true"
              aria-labelledby="delete-profile-dialog-title"
              aria-describedby="delete-profile-dialog-description"
              className="w-full max-w-md rounded-xl border border-gray-200 bg-white p-5 shadow-xl"
            >
              <h3 id="delete-profile-dialog-title" className="text-base font-bold text-gray-900">Delete collected profile?</h3>
              <p id="delete-profile-dialog-description" className="mt-2 text-sm leading-relaxed text-gray-600">
                Are you sure you want to delete this collected profile? This action cannot be undone.
              </p>
              {profileDeleteError && <p role="alert" className="mt-3 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">{profileDeleteError}</p>}
              <div className="mt-5 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => {
                    if (deletingProfileId === null) {
                      setProfilePendingDelete(null)
                      setProfileDeleteError('')
                    }
                  }}
                  disabled={deletingProfileId !== null || isLoadingSkillMetadata}
                  className="rounded-md border border-gray-300 px-4 py-2 text-sm font-semibold text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => deleteProfile(profilePendingDelete)}
                  disabled={deletingProfileId !== null || isLoadingSkillMetadata}
                  className="rounded-md bg-red-600 px-4 py-2 text-sm font-semibold text-white hover:bg-red-700 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {deletingProfileId !== null ? 'Deleting...' : 'Delete'}
                </button>
              </div>
            </div>
          </div>
        )}
        {isLoadingProfiles ? (
          <div className="p-8 text-center text-xs text-gray-500">Loading your saved profile details...</div>
        ) : profiles.length ? (
          <ul className="divide-y divide-gray-100">
            {profiles.map((profile) => (
              <li key={profile.id} className="flex flex-col gap-3 p-4 sm:flex-row sm:items-start sm:justify-between sm:p-5">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <UserRound className="h-4 w-4 text-brand" />
                    <h3 className="text-sm font-semibold text-gray-900">{profile.full_name || 'Unnamed profile'}</h3>
                    <span className="rounded bg-gray-100 px-2 py-0.5 text-[10px] font-semibold text-gray-600">{profile.source}</span>
                  </div>
                  {profile.headline && <p className="mt-1 text-xs text-gray-600">{profile.headline}</p>}
                  {profile.location && <p className="mt-1 text-[11px] text-gray-500">{profile.location}</p>}
                  {profile.skills?.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {profile.skills.map((skill) => <span key={skill} className="rounded border border-emerald-100 bg-emerald-50 px-2 py-0.5 text-[10px] font-medium text-emerald-800">{skill}</span>)}
                    </div>
                  )}
                  {profile.projects?.length > 0 && <p className="mt-2 text-[11px] text-gray-500">{profile.projects.length} public project{profile.projects.length === 1 ? '' : 's'}</p>}
                </div>
                <div className="flex shrink-0 flex-wrap items-center gap-3">
                  <a href={profile.source_url} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1.5 text-xs font-semibold text-brand hover:underline">
                    View source <ExternalLink className="h-3.5 w-3.5" />
                  </a>
                  <button
                    type="button"
                    onClick={() => {
                      setProfileDeleteError('')
                      setProfileDeleteNotice('')
                      setProfilePendingDelete(profile)
                    }}
                    disabled={deletingProfileId !== null || isLoadingSkillMetadata}
                    className="inline-flex items-center gap-1.5 rounded-md border border-red-200 px-3 py-1.5 text-xs font-semibold text-red-700 transition-colors hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-50"
                    aria-label={`Delete collected profile ${profile.full_name || profile.source_url}`}
                  >
                    <Trash2 className={`h-3.5 w-3.5 ${deletingProfileId === profile.id ? 'animate-pulse' : ''}`} />
                    {deletingProfileId === profile.id ? 'Deleting...' : 'Delete'}
                  </button>
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <div className="p-8 text-center text-xs text-gray-500">No collected profiles yet.</div>
        )}
      </section>
    </div>
  )
}

export default CandidateProfileCollection