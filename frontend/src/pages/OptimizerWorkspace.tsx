import { useState, useRef, useEffect } from "react"
import { useNavigate } from "react-router-dom"
import { Button } from "../components/ui/button"
import { AnalysisResults, type AnalysisResult } from "../components/AnalysisResults"
import { GeneratorResults } from "../components/GeneratorResults"
import { ArrowLeft, Play, Wand2, Database, Sparkles, ShieldAlert, Star } from "lucide-react"
import { motion, AnimatePresence } from "framer-motion"
import { ProConnectionModal } from "../components/ProConnectionModal"
import { apiUrl, resolveApiBaseUrl } from "../lib/apiBase"

const MISSING_API_BASE = "API address is not configured. Set VITE_API_BASE_URL for this build."

function configuredApiBase(): string | null {
    return resolveApiBaseUrl(import.meta.env.VITE_API_BASE_URL, import.meta.env.MODE)
}

interface OptimizerWorkspaceProps {
    mode: "optimizer" | "generator"
}

const OPTIMIZER_STEPS = [
    { icon: "🔍", text: "Reading the query text..." },
    { icon: "🔗", text: "Looking for a few common query patterns..." },
    { icon: "📊", text: "Requesting an estimated review. Database execution is not measured..." },
    { icon: "⚡", text: "Asking for a suggested rewrite. Nothing is measured..." },
    { icon: "🛠️", text: "Preparing suggestions from the reply..." },
    { icon: "✨", text: "Please have patience — we're making sure your wait is worth it." },
]

const GENERATOR_STEPS = [
    { icon: "📖", text: "Reading your schema context..." },
    { icon: "🧠", text: "Understanding the natural language intent..." },
    { icon: "🔗", text: "Mapping relationships between tables..." },
    { icon: "⚙️", text: "Drafting a query from the description..." },
    { icon: "🧪", text: "Drafting a query. Syntax is not checked against a database..." },
    { icon: "✨", text: "Almost done — making sure your wait is worth it." },
]

const DIALECTS = [
    { id: "postgresql", name: "PostgreSQL", icon: "🐘" },
    { id: "mysql", name: "MySQL", icon: "🐬" },
    { id: "sqlite", name: "SQLite", icon: "📦" },
    { id: "mongodb", name: "MongoDB", icon: "🍃" },
]

const MONGODB_STEPS = [
    { icon: "🍃", text: "Parsing your collection schema..." },
    { icon: "🔗", text: "Analyzing document relationships and references..." },
    { icon: "📊", text: "Evaluating aggregation pipeline stages..." },
    { icon: "⚡", text: "Noting index-related keywords. Index use is not measured..." },
    { icon: "🛠️", text: "Drafting a pipeline suggestion. Performance is not measured..." },
    { icon: "✨", text: "Please have patience — we're making sure your wait is worth it." },
]

// Spring physics preset for bouncy panel entrances
const springIn = (delay = 0) => ({
    initial: { opacity: 0, y: 28, scale: 0.97 },
    animate: { opacity: 1, y: 0, scale: 1 },
    transition: {
        type: "spring" as const,
        stiffness: 280,
        damping: 22,
        delay,
    },
})

const slideLeft = (delay = 0) => ({
    initial: { opacity: 0, x: -32, scale: 0.97 },
    animate: { opacity: 1, x: 0, scale: 1 },
    transition: { type: "spring" as const, stiffness: 300, damping: 24, delay },
})

const slideRight = (delay = 0) => ({
    initial: { opacity: 0, x: 32, scale: 0.97 },
    animate: { opacity: 1, x: 0, scale: 1 },
    transition: { type: "spring" as const, stiffness: 300, damping: 24, delay },
})

function formatAnalysisSource(source: unknown): string {
    switch (source) {
        case "gemini":
            return "Gemini"
        case "groq":
            return "Groq"
        case "demo":
            return "Demo"
        case "error":
            return "Error"
        default:
            return "Unknown source"
    }
}

const SAFE_SERVER_MESSAGES = new Set([
    "Analysis failed",
    "SQL generation failed",
    "AI analysis failed.",
    "AI analysis timed out.",
    "AI generation failed.",
    "AI generation timed out.",
    "The model response could not be read.",
    "The model response was truncated.",
    "The request is too large to send to the model.",
    "AI analysis failed after the fallback provider returned an error.",
    "AI generation failed after the fallback provider returned an error.",
    "AI analysis failed because the primary provider was unavailable and no fallback provider is configured.",
    "AI generation failed because the primary provider was unavailable and no fallback provider is configured.",
    "Paid provider access is not authorized.",
    "Rate limit exceeded. Try again later.",
    "You have reached today's free limit of 5 uses for this tool. Please try again tomorrow.",
    "The analysis response was incomplete.",
    "The generation response was incomplete.",
    "The server returned a response that was not valid JSON.",
])

function displayErrorMessage(message: string): string {
    const text = message.trim()
    if (SAFE_SERVER_MESSAGES.has(text)) return text
    return "The request could not be completed. Try again later."
}

function looksLikeExtractedQuery(query: string, isMongo: boolean): boolean {
    const text = query.trim()
    if (isMongo) return /^(?:db\.|\[|\{)/.test(text)
    return /^(?:select|with|insert|update|delete)\b/i.test(text)
}

const PATH_ROOTS = new Set([
    "etc", "usr", "home", "var", "tmp", "proc", "dev", "opt", "bin", "sbin",
    "windows", "users", "root", "system32",
])

function stripQuoted(text: string): string {
    return text.replace(/'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`(?:[^`\\]|\\.)*`/g, " ")
}

function sqlParensBalanced(text: string): boolean {
    let depth = 0
    for (const char of text) {
        if (char === "(") depth += 1
        else if (char === ")") {
            depth -= 1
            if (depth < 0) return false
        }
    }
    return depth === 0
}

function sqlTokenOk(token: string): boolean {
    const core = token.replace(/^[,;]+|[,;]+$/g, "")
    if (!core || /^[()[\]{}]+$/.test(core)) return true
    if (/^[=<>!+\-*/%.,;:|&~@^#]+$/.test(core)) return true
    if (/^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S+$/.test(core)) return false
    if (core.includes("..") || core.includes("\\") || core.includes("/") || core.includes("://")) return false
    return /^[A-Za-z0-9_$.:<>!=+\-*|~@^#%()[\],]+$/.test(core)
}

function explanationTokenOk(token: string): boolean {
    const bare = token.replace(/^[.,;:()[\]{}]+|[.,;:()[\]{}]+$/g, "")
    if (!bare) return true
    if (/^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S+$/.test(bare)) return false
    if (bare.includes("\\") || bare.includes("://") || bare.includes("..")) return false
    if (bare.startsWith("/") || bare.startsWith("~")) return false
    const slashAt = bare.indexOf("/")
    if (slashAt < 0) return true
    if (bare.includes("/", slashAt + 1)) return false
    const left = bare.slice(0, slashAt)
    const right = bare.slice(slashAt + 1)
    if (!left || !right) return false
    if (PATH_ROOTS.has(left.toLowerCase())) return false
    return /^[A-Za-z][A-Za-z0-9_-]*$/.test(left) && /^[A-Za-z][A-Za-z0-9_-]*$/.test(right)
}

function generationIsDisplayable(query: string, explanation: string, isMongo: boolean): boolean {
    const lines = query.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
    if (lines.length === 0 || !looksLikeExtractedQuery(query, isMongo)) return false
    const queryOk = isMongo
        ? lines.every((line) => line.startsWith("//") || line.startsWith("db.") || /[[\]{}$]/.test(line))
        : lines.every((line) => {
            if (line.startsWith("--") || line.startsWith("/*") || line.startsWith("*") || line.startsWith("//")) return true
            const tokens = stripQuoted(line).split(/\s+/).filter(Boolean)
            return tokens.length > 0 && tokens.every(sqlTokenOk)
        })
    if (!queryOk) return false
    if (!isMongo && !sqlParensBalanced(stripQuoted(query))) return false
    for (const line of explanation.split(/\r?\n/)) {
        const stripped = line.trim()
        if (!stripped) continue
        for (const token of stripQuoted(stripped).split(/\s+/)) {
            if (!explanationTokenOk(token)) return false
        }
    }
    return true
}

function messageFromErrorBody(data: unknown, status: number): string {
    if (data && typeof data === "object" && "detail" in data) {
        const detail = (data as { detail?: unknown }).detail
        if (typeof detail === "string" && detail.trim()) return detail
        if (Array.isArray(detail)) {
            const messages = detail.flatMap((item) => {
                if (!item || typeof item !== "object" || !("msg" in item)) return []
                const msg = (item as { msg?: unknown }).msg
                return typeof msg === "string" && msg.trim() ? [msg.trim()] : []
            })
            if (messages.length > 0) return messages.join(" ")
        }
    }
    return `Request failed (${status}).`
}

async function postJson(url: string, body: unknown): Promise<{ ok: true; data: unknown } | { ok: false; message: string }> {
    let response: Response
    try {
        // Public browser calls send JSON only. Do not attach a bearer token.
        response = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        })
    } catch (err) {
        console.error(err)
        return { ok: false, message: "Could not reach the server. Check your connection and try again." }
    }

    const raw = await response.text()
    let data: unknown = null
    if (raw) {
        try {
            data = JSON.parse(raw)
        } catch {
            return {
                ok: false,
                message: response.ok
                    ? "The server returned a response that was not valid JSON."
                    : `Request failed (${response.status}).`,
            }
        }
    }

    if (!response.ok) {
        const message = messageFromErrorBody(data, response.status)
        if (response.status === 422) return { ok: false, message }
        return { ok: false, message: displayErrorMessage(message) }
    }
    return { ok: true, data }
}

function isAnalysisPayload(data: unknown): data is AnalysisResult {
    if (!data || typeof data !== "object") return false
    const row = data as Record<string, unknown>
    return typeof row.original_query === "string"
        && typeof row.explanation === "string"
        && Array.isArray(row.suggestions)
        && !!row.execution_plan
        && typeof row.execution_plan === "object"
}

type GeneratedQuery = {
    query: string
    explanation: string
    analysis_source?: string | null
}

function isGenerationPayload(data: unknown): data is GeneratedQuery {
    if (!data || typeof data !== "object") return false
    const row = data as Record<string, unknown>
    return typeof row.query === "string" && typeof row.explanation === "string"
}

export default function OptimizerWorkspace({ mode }: OptimizerWorkspaceProps) {
    const navigate = useNavigate()
    const outputRef = useRef<HTMLDivElement>(null)

    // Joint State
    const [dialect, setDialect] = useState("postgresql")
    const isMongo = dialect === "mongodb"

    // Optimizer State
    const [sqlQuery, setSqlQuery] = useState("SELECT * FROM users WHERE active = true")
    const [analysisResult, setAnalysisResult] = useState<AnalysisResult | null>(null)

    // PRO Feature State
    const [isProModalOpen, setIsProModalOpen] = useState(false)

    // Generator State
    const [schemaInput, setSchemaInput] = useState<string>("CREATE TABLE users (id INT, name TEXT, active BOOLEAN);")
    const [questionInput, setQuestionInput] = useState<string>("Show me all active users")
    const [generatorResult, setGeneratorResult] = useState<GeneratedQuery | null>(null)

    const [loading, setLoading] = useState(false)
    const [requestError, setRequestError] = useState<string | null>(null)

    const scrollToOutput = () => {
        setTimeout(() => {
            outputRef.current?.scrollIntoView({ behavior: "smooth", block: "start" })
        }, 200)
    }

    const handleAnalyze = async () => {
        setLoading(true)
        setAnalysisResult(null)
        setRequestError(null)
        try {
            const apiBase = configuredApiBase()
            if (!apiBase) {
                setRequestError(MISSING_API_BASE)
                return
            }
            const result = await postJson(apiUrl(apiBase, "/analyze"), {
                query: sqlQuery,
                dialect,
            })
            if (!result.ok) {
                setRequestError(result.message)
                return
            }
            if (!isAnalysisPayload(result.data)) {
                setRequestError("The analysis response was incomplete.")
                return
            }
            if (result.data.analysis_source === "error") {
                setRequestError(displayErrorMessage(result.data.explanation || "Analysis failed."))
                return
            }
            setAnalysisResult(result.data)
            scrollToOutput()
        } finally {
            setLoading(false)
        }
    }

    const handleGenerate = async () => {
        setLoading(true)
        setGeneratorResult(null)
        setRequestError(null)
        try {
            const apiBase = configuredApiBase()
            if (!apiBase) {
                setRequestError(MISSING_API_BASE)
                return
            }
            const result = await postJson(apiUrl(apiBase, "/generate-sql"), {
                schema_def: schemaInput,
                question: questionInput,
                dialect,
            })
            if (!result.ok) {
                setRequestError(result.message)
                return
            }
            if (!isGenerationPayload(result.data)) {
                setRequestError("The generation response was incomplete.")
                return
            }
            if (result.data.analysis_source === "error") {
                setRequestError(displayErrorMessage(result.data.explanation || "SQL generation failed."))
                return
            }
            if (!generationIsDisplayable(result.data.query, result.data.explanation, isMongo)) {
                setRequestError("The request could not be completed. Try again later.")
                return
            }
            setGeneratorResult(result.data)
            scrollToOutput()
        } finally {
            setLoading(false)
        }
    }

    const hasResult = mode === "optimizer" ? !!analysisResult : !!generatorResult
    const activeSource = mode === "optimizer" ? analysisResult?.analysis_source : generatorResult?.analysis_source

    return (
        <div className="relative min-h-screen flex flex-col bg-[#030014] text-white selection:bg-purple-500/30 font-sans">

            {/* Background ambient glows */}
            <div className="fixed inset-0 z-0 pointer-events-none overflow-hidden">
                <div className="absolute top-[-20%] left-[-10%] w-[600px] h-[600px] rounded-full bg-purple-600/15 blur-[130px] animate-pulse" />
                <div className="absolute bottom-[-10%] right-[-10%] w-[500px] h-[500px] rounded-full bg-blue-600/15 blur-[120px]" />
                <div className="absolute top-[40%] left-[50%] w-[300px] h-[300px] rounded-full bg-pink-600/10 blur-[100px]" />
                <div className="absolute inset-0 opacity-[0.08] bg-[url('https://grainy-gradients.vercel.app/noise.svg')] brightness-100 contrast-150 mix-blend-overlay" />
            </div>

            {/* ─── Sticky Header ─── */}
            <header className="h-auto border-b border-white/10 flex-none bg-[#030014]/85 backdrop-blur-md z-50 sticky top-0 shadow-[0_1px_0_rgba(255,255,255,0.06)]">
                {/* Main header row */}
                <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-4 md:px-6 py-2">
                    <div className="flex items-center gap-3 min-w-0 flex-1 basis-[12rem]">
                        <Button
                            variant="ghost"
                            size="icon"
                            onClick={() => navigate("/")}
                            aria-label="Back to home"
                            className="shrink-0 hover:bg-white/10 text-gray-400 hover:text-white transition-all hover:scale-110 active:scale-95"
                        >
                            <ArrowLeft className="h-5 w-5" />
                        </Button>
                        <div className="flex flex-col min-w-0">
                            <h1 className="font-bold text-lg leading-tight tracking-wide bg-clip-text text-transparent bg-gradient-to-r from-blue-400 to-purple-400">
                                {mode === "optimizer"
                                    ? (isMongo ? "Pipeline Review" : "Query Optimizer")
                                    : "Text-to-Query"}
                            </h1>
                            <span className="text-[10px] text-gray-500 font-mono tracking-wider uppercase">No database connection</span>
                        </div>
                    </div>

                    <div className="flex flex-wrap items-center justify-end gap-2 w-full min-[1024px]:w-auto min-[1024px]:ml-auto">
                        {/* PRO Button */}
                        <motion.button
                            whileHover={{ scale: 1.05 }}
                            whileTap={{ scale: 0.95 }}
                            onClick={() => setIsProModalOpen(true)}
                            className="relative group overflow-hidden min-h-11 px-4 md:px-5 rounded-full bg-gradient-to-r from-indigo-500/20 via-purple-500/20 to-pink-500/20 border border-purple-500/30 font-semibold text-xs text-white shadow-[0_0_15px_rgba(168,85,247,0.4)] flex items-center gap-1.5"
                        >
                            <span className="absolute inset-0 bg-gradient-to-r from-indigo-500 via-purple-500 to-pink-500 opacity-0 group-hover:opacity-20 transition-opacity duration-300" />
                            <Star className="w-3.5 h-3.5 text-yellow-300 drop-shadow-[0_0_8px_rgba(253,224,71,0.8)] fill-yellow-300" />
                            <span className="bg-clip-text text-transparent bg-gradient-to-r from-indigo-200 via-purple-200 to-pink-200 tracking-wider">PRO</span>
                        </motion.button>

                        {/* Dialect Selector. Names stay hidden until the row can hold them. */}
                        <span className="text-xs text-gray-500 uppercase tracking-widest hidden min-[1024px]:block">Dialect:</span>
                        <div className="flex bg-white/5 p-1 rounded-lg border border-white/10">
                            {DIALECTS.map((d) => (
                                <button
                                    key={d.id}
                                    onClick={() => setDialect(d.id)}
                                    aria-label={d.name}
                                    aria-pressed={dialect === d.id}
                                    className={`flex items-center justify-center gap-1.5 min-h-11 min-w-11 px-3 rounded-md text-xs font-medium transition-all duration-200 ${dialect === d.id
                                        ? "bg-gradient-to-r from-purple-500/25 to-blue-500/25 text-blue-200 border border-blue-500/30 shadow-[0_0_12px_rgba(59,130,246,0.25)]"
                                        : "text-gray-400 hover:bg-white/5 hover:text-gray-200"
                                        }`}
                                >
                                    <span aria-hidden="true">{d.icon}</span>
                                    <span className="hidden min-[1024px]:inline">{d.name}</span>
                                </button>
                            ))}
                        </div>

                        {/* Mode Switcher */}
                        <div className="flex bg-white/5 p-1 rounded-lg border border-white/10">
                            <button
                                onClick={() => navigate("/optimizer")}
                                aria-pressed={mode === "optimizer"}
                                className={`text-xs min-h-11 px-4 rounded-md transition-all duration-200 ${mode === "optimizer" ? "bg-white/10 text-white shadow-sm" : "text-gray-500 hover:text-gray-300"}`}
                            >
                                Optimizer
                            </button>
                            <button
                                onClick={() => navigate("/generator")}
                                aria-pressed={mode === "generator"}
                                className={`text-xs min-h-11 px-4 rounded-md transition-all duration-200 ${mode === "generator" ? "bg-white/10 text-white shadow-sm" : "text-gray-500 hover:text-gray-300"}`}
                            >
                                Generator
                            </button>
                        </div>
                    </div>
                </div>

                {/* Privacy Warning — inside header, never overlaps content */}
                <div className="px-4 md:px-6 pb-2.5">
                    <div className="flex items-center gap-2.5 text-xs text-amber-400/80 bg-amber-500/8 border border-amber-500/20 rounded-lg px-4 py-2">
                        <ShieldAlert className="h-3.5 w-3.5 flex-shrink-0 text-amber-500" />
                        <span>Your schema is sent to Google Gemini for analysis. <strong className="text-amber-300">Avoid sharing real PII or production credentials.</strong></span>
                    </div>
                </div>
            </header>

            {/* ─── Main Scrollable Content ─── */}
            <div className="relative z-10 flex-1 overflow-y-auto">
                <div className="max-w-[1600px] mx-auto px-4 md:px-6 py-6 space-y-6">

                    {/* ═══════════════════════════════════════ */}
                    {/* INPUT SECTION                          */}
                    {/* ═══════════════════════════════════════ */}

                    {mode === "optimizer" ? (
                        /* ── Optimizer: full-width SQL editor ── */
                        <motion.div {...springIn(0)} className="space-y-4">
                            <div className="flex flex-col gap-2 bg-white/[0.04] backdrop-blur-sm border border-white/10 rounded-2xl p-5 shadow-2xl ring-1 ring-white/5 min-h-[320px]">
                                <label className="text-sm font-semibold text-blue-300/90 flex items-center gap-2 mb-1">
                                    <Database className="h-4 w-4" />
                                    {isMongo ? "MongoDB Query / Pipeline" : "Input SQL Query"}
                                </label>
                                <textarea
                                    className="w-full h-[300px] bg-black/60 border border-white/10 rounded-xl p-4 resize-none focus:outline-none focus:ring-2 focus:ring-blue-500/40 focus:border-blue-500/40 font-mono text-sm text-gray-200 placeholder:text-gray-600 shadow-inner transition-all duration-200 leading-relaxed"
                                    placeholder={isMongo ? "db.collection.aggregate([\n  { $match: { ... } },\n  { $group: { ... } }\n])" : "SELECT * FROM users WHERE ..."}
                                    value={sqlQuery}
                                    onChange={(e) => setSqlQuery(e.target.value)}
                                    spellCheck={false}
                                />
                            </div>

                            {/* Analyze Button */}
                            <motion.div
                                whileHover={{ scale: 1.015 }}
                                whileTap={{ scale: 0.97 }}
                                transition={{ type: "spring", stiffness: 400, damping: 20 }}
                            >
                                <Button
                                    onClick={handleAnalyze}
                                    disabled={loading}
                                    className="w-full h-13 text-base font-semibold bg-gradient-to-r from-blue-600 to-purple-600 hover:from-blue-500 hover:to-purple-500 border-0 shadow-[0_0_24px_rgba(79,70,229,0.45)] transition-shadow hover:shadow-[0_0_40px_rgba(79,70,229,0.65)] rounded-xl"
                                    variant="default"
                                >
                                    {loading ? (
                                        <div className="flex items-center gap-3">
                                            <div className="h-4 w-4 border-2 border-white/40 border-t-white rounded-full animate-spin" />
                                            <span>Reviewing...</span>
                                        </div>
                                    ) : (
                                        <><Play className="mr-2 h-5 w-5 fill-white" /> Review query</>
                                    )}
                                </Button>
                            </motion.div>
                        </motion.div>
                    ) : (
                        /* ── Generator: Schema LEFT | Question RIGHT ── */
                        <div className="space-y-4">
                            <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">

                                {/* Left: Schema */}
                                <motion.div
                                    {...slideLeft(0)}
                                    className="flex flex-col gap-2 bg-white/[0.04] backdrop-blur-sm border border-white/10 rounded-2xl p-5 shadow-2xl ring-1 ring-white/5 min-h-[320px]"
                                >
                                    <label className="text-sm font-semibold text-blue-300/90 flex items-center gap-2 mb-1">
                                        <Database className="h-4 w-4" />
                                        {isMongo ? "Collection Schema / Sample Docs" : "Schema Context"}
                                        <span className="ml-auto text-[10px] text-gray-500 font-mono font-normal uppercase tracking-wider">
                                            {isMongo ? "JSON / BSON" : "SQL DDL"}
                                        </span>
                                    </label>
                                    <textarea
                                        className="flex-1 bg-black/60 border border-white/10 rounded-xl p-4 resize-none focus:outline-none focus:ring-2 focus:ring-blue-500/40 focus:border-blue-500/40 font-mono text-sm text-gray-200 placeholder:text-gray-600 shadow-inner transition-all duration-200 min-h-[260px] leading-relaxed"
                                        placeholder={isMongo ? '{\n  "_id": "ObjectId",\n  "name": "String",\n  "email": "String"\n}' : "CREATE TABLE users (\n  id INT PRIMARY KEY,\n  name TEXT\n);"}
                                        value={schemaInput}
                                        onChange={(e) => setSchemaInput(e.target.value)}
                                        spellCheck={false}
                                    />
                                </motion.div>

                                {/* Right: Question */}
                                <motion.div
                                    {...slideRight(0.08)}
                                    className="flex flex-col gap-2 bg-white/[0.04] backdrop-blur-sm border border-white/10 rounded-2xl p-5 shadow-2xl ring-1 ring-white/5 min-h-[320px]"
                                >
                                    <label className="text-sm font-semibold text-purple-300/90 flex items-center gap-2 mb-1">
                                        <Sparkles className="h-4 w-4" />
                                        Natural Language Question
                                        <span className="ml-auto text-[10px] text-gray-500 font-mono font-normal uppercase tracking-wider">Plain English</span>
                                    </label>
                                    <textarea
                                        className="flex-1 bg-black/60 border border-white/10 rounded-xl p-4 resize-none focus:outline-none focus:ring-2 focus:ring-purple-500/40 focus:border-purple-500/40 font-sans text-base text-gray-200 placeholder:text-gray-600 shadow-inner transition-all duration-200 min-h-[260px] leading-relaxed"
                                        placeholder="e.g. Find all users who placed more than 5 orders in the last quarter, grouped by country and ordered by total spend..."
                                        value={questionInput}
                                        onChange={(e) => setQuestionInput(e.target.value)}
                                    />
                                </motion.div>
                            </div>

                            {/* Generate Button — full width below both panes */}
                            <motion.div
                                {...springIn(0.14)}
                                whileHover={{ scale: 1.015 }}
                                whileTap={{ scale: 0.97 }}
                                transition={{ type: "spring", stiffness: 400, damping: 20 }}
                            >
                                <Button
                                    onClick={handleGenerate}
                                    disabled={loading}
                                    className="w-full h-13 text-base font-semibold bg-gradient-to-r from-purple-600 to-pink-600 hover:from-purple-500 hover:to-pink-500 border-0 shadow-[0_0_24px_rgba(236,72,153,0.4)] transition-shadow hover:shadow-[0_0_40px_rgba(236,72,153,0.65)] rounded-xl"
                                    variant="default"
                                >
                                    {loading ? (
                                        <div className="flex items-center gap-3">
                                            <div className="h-4 w-4 border-2 border-white/40 border-t-white rounded-full animate-spin" />
                                            <span>Generating Logic...</span>
                                        </div>
                                    ) : (
                                        <><Wand2 className="mr-2 h-5 w-5" /> {isMongo ? "Generate Pipeline" : "Generate SQL Query"}</>
                                    )}
                                </Button>
                            </motion.div>
                        </div>
                    )}

                    {/* ═══════════════════════════════════════ */}
                    {/* OUTPUT SECTION — appears below inputs  */}
                    {/* ═══════════════════════════════════════ */}

                    <AnimatePresence mode="wait">
                        {loading && (
                            <LoadingPanel mode={mode} isMongo={isMongo} />
                        )}

                        {!loading && requestError && (
                            <div
                                role="alert"
                                className="bg-red-500/10 border border-red-500/30 rounded-2xl px-6 py-5 text-sm text-red-200"
                            >
                                {requestError}
                            </div>
                        )}

                        {!loading && !requestError && hasResult && (
                            <div
                                ref={outputRef}
                                className="bg-[#0a0a0f]/70 backdrop-blur-xl border border-white/10 rounded-2xl shadow-2xl ring-1 ring-white/5 overflow-hidden"
                            >
                                {/* Output panel header */}
                                <div className="h-14 border-b border-white/10 flex items-center justify-between px-6 bg-white/[0.04]">
                                    <div className="flex items-center gap-2.5">
                                        <motion.div
                                            animate={{ scale: [1, 1.3, 1] }}
                                            transition={{ duration: 1.5, repeat: Infinity, ease: "easeInOut" }}
                                            className="w-2 h-2 rounded-full bg-green-400 shadow-[0_0_8px_rgba(74,222,128,0.8)]"
                                        />
                                        <h2 className="text-xs font-bold text-gray-300 uppercase tracking-widest">
                                            {mode === "optimizer" ? "Analysis Report" : "Generated Output"}
                                        </h2>
                                    </div>
                                    <span className="text-[10px] text-gray-600 font-mono">{formatAnalysisSource(activeSource)} · {new Date().toLocaleTimeString()}</span>
                                </div>

                                {/* Scrollable results */}
                                <div className="p-6 custom-scrollbar">
                                    {mode === "optimizer" && analysisResult && <AnalysisResults result={analysisResult} />}
                                    {mode === "generator" && generatorResult && <GeneratorResults result={generatorResult} isMongo={isMongo} />}
                                </div>
                            </div>
                        )}

                        {!loading && !requestError && !hasResult && (
                            <motion.div
                                key="empty"
                                {...springIn(0.3)}
                                exit={{ opacity: 0, scale: 0.96 }}
                                className="bg-white/[0.02] border border-dashed border-white/10 rounded-2xl p-16 flex flex-col items-center gap-4 text-gray-600"
                            >
                                <motion.div
                                    animate={{ y: [0, -8, 0] }}
                                    transition={{ duration: 2.5, repeat: Infinity, ease: "easeInOut" }}
                                    className="w-20 h-20 rounded-2xl bg-white/5 flex items-center justify-center border border-white/10"
                                >
                                    <Sparkles className="h-8 w-8 text-gray-500" />
                                </motion.div>
                                <p className="font-mono text-sm">
                                    {mode === "optimizer"
                                        ? "Paste your SQL above and choose Review query"
                                        : "Fill in your schema and question, then choose Generate"}
                                </p>
                                <p className="text-xs text-gray-700">Results will appear here</p>
                            </motion.div>
                        )}
                    </AnimatePresence>

                    {/* Bottom padding */}
                    <div className="h-8" />
                </div>
            </div>

            {/* PRO Modal */}
            <ProConnectionModal isOpen={isProModalOpen} onClose={() => setIsProModalOpen(false)} />

            {/* Custom scrollbar styles */}
            <style>{`
                .custom-scrollbar::-webkit-scrollbar { width: 5px; }
                .custom-scrollbar::-webkit-scrollbar-track { background: rgba(255,255,255,0.03); }
                .custom-scrollbar::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.15); border-radius: 10px; }
                .custom-scrollbar::-webkit-scrollbar-thumb:hover { background: rgba(255,255,255,0.28); }
                .h-13 { height: 3.25rem; }
            `}</style>
        </div>
    )
}

// ─── Rotating Loading Panel ─────────────────────────────────────────────────
function LoadingPanel({ mode, isMongo }: { mode: "optimizer" | "generator"; isMongo: boolean }) {
    const steps = isMongo
        ? MONGODB_STEPS
        : mode === "optimizer" ? OPTIMIZER_STEPS : GENERATOR_STEPS
    const [stepIdx, setStepIdx] = useState(0)

    useEffect(() => {
        const interval = setInterval(() => {
            setStepIdx((prev) => (prev < steps.length - 1 ? prev + 1 : prev))
        }, 3200)
        return () => clearInterval(interval)
    }, [steps.length])

    const current = steps[stepIdx]
    const isLast = stepIdx === steps.length - 1

    return (
        <motion.div
            key="loader"
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.95 }}
            transition={{ type: "spring", stiffness: 300, damping: 25 }}
            className="bg-white/[0.04] border border-white/10 rounded-2xl px-8 py-14 flex flex-col items-center gap-8 shadow-2xl"
        >
            {/* Dual-ring spinner */}
            <div className="relative">
                <div className="h-16 w-16 border-4 border-t-purple-500 border-r-blue-500 border-b-pink-500 border-l-transparent rounded-full animate-spin" />
                <div className="absolute inset-0 border-4 border-white/5 rounded-full" />
                <div
                    className="absolute inset-2 border-2 border-t-pink-400/50 border-transparent rounded-full animate-spin"
                    style={{ animationDirection: "reverse", animationDuration: "0.75s" }}
                />
                {/* Center icon */}
                <div className="absolute inset-0 flex items-center justify-center text-lg">
                    <AnimatePresence mode="wait">
                        <motion.span
                            key={stepIdx}
                            initial={{ opacity: 0, scale: 0.5 }}
                            animate={{ opacity: 1, scale: 1 }}
                            exit={{ opacity: 0, scale: 0.5 }}
                            transition={{ duration: 0.25 }}
                        >
                            {current.icon}
                        </motion.span>
                    </AnimatePresence>
                </div>
            </div>

            {/* Rotating message */}
            <div className="text-center space-y-3 max-w-sm">
                <AnimatePresence mode="wait">
                    <motion.p
                        key={stepIdx}
                        initial={{ opacity: 0, y: 10 }}
                        animate={{ opacity: 1, y: 0 }}
                        exit={{ opacity: 0, y: -10 }}
                        transition={{ duration: 0.4, ease: "easeInOut" }}
                        className={`text-sm font-medium leading-relaxed ${isLast ? "text-purple-300" : "text-gray-300"}`}
                    >
                        {current.text}
                    </motion.p>
                </AnimatePresence>
                <p className="text-[11px] text-gray-600 font-mono tracking-wide animate-pulse">
                    Waiting for a result
                </p>
            </div>

            {/* Step progress dots */}
            <div className="flex items-center gap-2">
                {steps.map((_, i) => (
                    <motion.div
                        key={i}
                        animate={{
                            width: i === stepIdx ? 20 : 6,
                            backgroundColor: i < stepIdx
                                ? "#a855f7"   /* completed: purple */
                                : i === stepIdx
                                    ? "#818cf8"   /* active: indigo */
                                    : "rgba(255,255,255,0.12)", /* pending: dim */
                        }}
                        transition={{ type: "spring", stiffness: 300, damping: 24 }}
                        className="h-1.5 rounded-full"
                    />
                ))}
            </div>
        </motion.div>
    )
}
