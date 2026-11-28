import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AnalysisResults } from '../components/AnalysisResults'
import OptimizerWorkspace from '../pages/OptimizerWorkspace'

const analysisPayload = {
    original_query: 'SELECT * FROM users',
    explanation: 'Demo explanation for the selected query.',
    suggestions: [],
    execution_plan: { node_type: 'Seq Scan', cost: 10, rows: 1 },
    optimized_query: 'SELECT id, name, email FROM users',
    analysis_source: 'demo',
    plan_origin: 'synthetic',
    database_connected: false,
    performance_measured: false,
}

function jsonResponse(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
    })
}

function renderOptimizer(mode: 'optimizer' | 'generator' = 'optimizer') {
    return render(
        <MemoryRouter>
            <OptimizerWorkspace mode={mode} />
        </MemoryRouter>
    )
}

afterEach(() => {
    vi.unstubAllGlobals()
})

describe('AnalysisResults provenance', () => {
    it('labels a synthetic plan as an estimate', () => {
        render(<AnalysisResults result={analysisPayload} />)
        expect(screen.getByText('Estimated plan')).toBeInTheDocument()
        expect(screen.getByText(/not a plan from a database engine/i)).toBeInTheDocument()
        expect(screen.queryByText('Execution Plan')).not.toBeInTheDocument()
    })
})

describe('OptimizerWorkspace request handling', () => {
    it('does not send authorization or provider keys from the browser', async () => {
        const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
            const headers = new Headers(init?.headers)
            expect(headers.get('Authorization')).toBeNull()
            expect(headers.get('X-Api-Key')).toBeNull()
            const blob = `${String(_url)}\n${JSON.stringify(init ?? {})}`
            expect(blob).not.toMatch(/AIza|gsk_/)
            return jsonResponse(analysisPayload)
        })
        vi.stubGlobal('fetch', fetchMock)
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        expect(await screen.findByText(/Demo ·/)).toBeInTheDocument()
        expect(fetchMock).toHaveBeenCalled()
    })

    it('shows the response source instead of always claiming Gemini', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(analysisPayload)))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        expect(await screen.findByText(/Demo ·/)).toBeInTheDocument()
        expect(screen.getByText('Estimated plan')).toBeInTheDocument()
        expect(screen.queryByText(/Gemini AI/)).not.toBeInTheDocument()
    })

    it('shows the daily limit message on a 429', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            detail: 'You have reached today\'s free limit of 5 uses for this tool. Please try again tomorrow.',
        }, 429)))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        expect(await screen.findByRole('alert')).toHaveTextContent(
            "You have reached today's free limit of 5 uses for this tool. Please try again tomorrow.",
        )
        expect(screen.queryByText('Analysis Report')).not.toBeInTheDocument()
    })

    it('shows an HTTP 500 without rendering the analysis report', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ detail: 'Analysis failed' }, 500)))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        expect(await screen.findByRole('alert')).toHaveTextContent('Analysis failed')
        expect(screen.queryByText('Analysis Report')).not.toBeInTheDocument()
        expect(screen.queryByText('Optimization Suggestions')).not.toBeInTheDocument()
    })

    it('shows a network failure without crashing', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => {
            throw new TypeError('Failed to fetch')
        }))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        expect(await screen.findByRole('alert')).toHaveTextContent(/Could not reach the server/i)
        expect(screen.queryByText('Analysis Report')).not.toBeInTheDocument()
    })

    it('shows a safe validation message and does not echo the submitted query', async () => {
        const marker = 'secret-query-marker-should-not-echo'
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            detail: [
                { type: 'value_error', loc: ['body', 'query'], msg: 'Query exceeds the maximum length of 20000 characters.' },
            ],
        }, 422)))
        renderOptimizer()

        fireEvent.change(screen.getByPlaceholderText(/SELECT \* FROM users/i), {
            target: { value: marker },
        })
        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('Query exceeds the maximum length of 20000 characters.')
        expect(alert).not.toHaveTextContent(marker)
        expect(screen.queryByText('Analysis Report')).not.toBeInTheDocument()
    })

    it('handles a non-JSON error body', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response('bad gateway', { status: 502 })))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        expect(await screen.findByRole('alert')).toHaveTextContent('Request failed (502).')
    })

    it('shows a safe provider error instead of a Gemini 403', async () => {
        const leak = '403 CONSUMER_SUSPENDED key=AIzaSYFAKEKEYFORTESTONLY000000 consumer projects/999001'
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            original_query: 'SELECT * FROM orders',
            explanation: leak,
            suggestions: [],
            execution_plan: {},
            optimized_query: leak,
            analysis_source: 'error',
        })))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The request could not be completed. Try again later.')
        expect(alert).not.toHaveTextContent('AIzaSYFAKEKEYFORTESTONLY000000')
        expect(alert).not.toHaveTextContent('CONSUMER_SUSPENDED')
        expect(alert).not.toHaveTextContent('projects/999001')
        expect(screen.queryByText('Analysis Report')).not.toBeInTheDocument()
    })

    it('shows a truncated model response as a safe 502 message', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            detail: 'The model response was truncated.',
        }, 502)))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The model response was truncated.')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
    })

    it('hides a provider secret returned in an HTTP error body', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            detail: '401 invalid api key gsk_FAKEGROQKEY999',
        }, 502)))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The request could not be completed. Try again later.')
        expect(alert).not.toHaveTextContent('gsk_FAKEGROQKEY999')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
    })

    it('hides a short unsafe HTTP detail that is not an application message', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            detail: 'sk-live-shortsecret',
        }, 500)))
        renderOptimizer()

        fireEvent.click(screen.getByRole('button', { name: /Review query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The request could not be completed. Try again later.')
        expect(alert).not.toHaveTextContent('sk-live-shortsecret')
        expect(screen.queryByText('Analysis Report')).not.toBeInTheDocument()
    })

    it('does not render a statement that is followed by untrusted query or explanation lines', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            query: 'SELECT id FROM users\nkey=AIzaSYFAKEKEYFORTESTONLY000000 projects/999001',
            explanation: 'Returns users.\nkey=AIzaSYFAKEKEYFORTESTONLY000000 projects/999001',
            analysis_source: 'gemini',
            plan_origin: 'none',
            database_connected: false,
            performance_measured: false,
        })))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The request could not be completed. Try again later.')
        expect(alert).not.toHaveTextContent('AIzaSYFAKEKEYFORTESTONLY000000')
        expect(alert).not.toHaveTextContent('projects/999001')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
        expect(screen.queryByText('SELECT id FROM users')).not.toBeInTheDocument()
    })

    it('does not render an unsafe body marked as a successful provider result', async () => {
        const leak = '403 CONSUMER_SUSPENDED key=AIzaSYFAKEKEYFORTESTONLY000000 consumer projects/999001 SELECT * FROM orders'
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            query: leak,
            explanation: leak,
            analysis_source: 'gemini',
            plan_origin: 'none',
            database_connected: false,
            performance_measured: false,
        })))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The request could not be completed. Try again later.')
        expect(alert).not.toHaveTextContent('AIzaSYFAKEKEYFORTESTONLY000000')
        expect(alert).not.toHaveTextContent('projects/999001')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
    })

    it('renders a demo CTE that uses SUM and AVG', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            query: `WITH Stats AS (
    SELECT
        region,
        SUM(amount) AS total_revenue,
        AVG(latency_ms) AS avg_latency
    FROM orders
    WHERE created_at >= NOW() - INTERVAL '24 hours'
    GROUP BY region
)
SELECT * FROM Stats`,
            explanation: '[Demo Mode — AI unavailable] CTE aggregating revenue and latency by region and category.',
            analysis_source: 'demo',
            plan_origin: 'none',
            database_connected: false,
            performance_measured: false,
        })))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        expect(await screen.findByText(/Generated Output/i)).toBeInTheDocument()
        expect(screen.getAllByText(/Demo/).length).toBeGreaterThan(0)
        expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })

    it('renders Groq SQL that uses date_trunc joins and windows', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            query: `WITH monthly AS (
    SELECT o.user_id, date_trunc('month', o.created_at) AS month, SUM(o.amount) AS revenue
    FROM orders o
    JOIN users u ON u.id = o.user_id
    GROUP BY o.user_id, date_trunc('month', o.created_at)
)
SELECT m.month, SUM(m.revenue) OVER (PARTITION BY m.user_id ORDER BY m.month) AS running_revenue
FROM monthly m`,
            explanation: 'Generated with CTE, join, date_trunc, aggregation, and a window.',
            analysis_source: 'groq',
            plan_origin: 'none',
            database_connected: false,
            performance_measured: false,
        })))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        expect(await screen.findByText(/Generated Output/i)).toBeInTheDocument()
        expect(screen.getByText(/Groq/)).toBeInTheDocument()
        expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })

    it('still renders a successful generation and its source', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({
            query: 'SELECT id FROM users',
            explanation: 'Unique generation explanation',
            analysis_source: 'groq',
            plan_origin: 'none',
            database_connected: false,
            performance_measured: false,
        })))
        renderOptimizer('generator')

        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))

        expect(await screen.findByText('Unique generation explanation')).toBeInTheDocument()
        expect(screen.getByText(/Groq/)).toBeInTheDocument()
        expect(screen.queryByText(/Gemini AI/)).not.toBeInTheDocument()
    })

    function generationOk(query: string, explanation: string) {
        return jsonResponse({
            query,
            explanation,
            analysis_source: 'groq',
            plan_origin: 'none',
            database_connected: false,
            performance_measured: false,
        })
    }

    async function generateAndExpectOutput(query: string, explanation: string, snippet: string) {
        vi.stubGlobal('fetch', vi.fn(async () => generationOk(query, explanation)))
        renderOptimizer('generator')
        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))
        expect(await screen.findByText(/Generated Output/i)).toBeInTheDocument()
        expect(screen.queryByRole('alert')).not.toBeInTheDocument()
        expect(document.body.textContent).toContain(snippet)
        expect(document.body.textContent).toContain(explanation)
    }

    it('renders COALESCE(SUM(amount), 0)', async () => {
        await generateAndExpectOutput(
            'SELECT COALESCE(SUM(amount), 0) AS total FROM orders',
            'Nested aggregate total.',
            'COALESCE(SUM(amount), 0)',
        )
    })

    it('renders ROUND(AVG(amount), 2)', async () => {
        await generateAndExpectOutput(
            'SELECT ROUND(AVG(amount), 2) AS avg_amount FROM orders',
            'Rounded average.',
            'ROUND(AVG(amount), 2)',
        )
    })

    it('renders SUM(CASE WHEN ... END)', async () => {
        await generateAndExpectOutput(
            "SELECT SUM(CASE WHEN status = 'open' THEN amount ELSE 0 END) AS open_amount FROM orders",
            'Conditional sum.',
            'SUM(CASE WHEN',
        )
    })

    it('renders created_at::date casts', async () => {
        await generateAndExpectOutput(
            'SELECT created_at::date AS day FROM orders',
            'Postgres date cast.',
            'created_at::date',
        )
    })

    it('renders CAST(amount AS NUMERIC)', async () => {
        await generateAndExpectOutput(
            'SELECT CAST(amount AS NUMERIC) AS amount FROM orders',
            'CAST expression.',
            'CAST(amount AS NUMERIC)',
        )
    })

    it("renders payload->>'name' JSON operators", async () => {
        await generateAndExpectOutput(
            "SELECT payload->>'name' AS name FROM events",
            'JSON text operator.',
            "payload->>'name'",
        )
    })

    it("renders payload#>>'{profile,name}' JSON path operators", async () => {
        await generateAndExpectOutput(
            "SELECT payload#>>'{profile,name}' AS name FROM events",
            'JSON path operator.',
            "payload#>>'{profile,name}'",
        )
    })

    it('renders CTE/window and kg/day explanations', async () => {
        await generateAndExpectOutput(
            `WITH monthly AS (
    SELECT COALESCE(SUM(o.amount), 0) AS revenue
    FROM orders o
)
SELECT ROUND(AVG(m.revenue) OVER (PARTITION BY 1), 2) FROM monthly m`,
            'Uses CTE/window functions and reports kg/day.',
            'COALESCE(SUM(o.amount), 0)',
        )
    })

    it('does not render path traversal in a successful generation body', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => generationOk(
            'SELECT * FROM ../etc/passwd',
            'notes',
        )))
        renderOptimizer('generator')
        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))
        const alert = await screen.findByRole('alert')
        expect(alert).toHaveTextContent('The request could not be completed. Try again later.')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
        expect(screen.queryByText('../etc/passwd')).not.toBeInTheDocument()
    })

    it('does not render unbalanced parentheses', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => generationOk(
            'SELECT (id FROM users',
            'notes',
        )))
        renderOptimizer('generator')
        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))
        expect(await screen.findByRole('alert')).toHaveTextContent('The request could not be completed. Try again later.')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
    })

    it('does not render an invalid statement prefix', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => generationOk(
            'this is not a statement',
            'nope',
        )))
        renderOptimizer('generator')
        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))
        expect(await screen.findByRole('alert')).toHaveTextContent('The request could not be completed. Try again later.')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
        expect(screen.queryByText('this is not a statement')).not.toBeInTheDocument()
    })

    it('does not render path-like or compact-assignment explanations', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => generationOk(
            'SELECT 1',
            'see /etc/passwd and docs/sql/guide.md and etc/passwd and n=1',
        )))
        renderOptimizer('generator')
        fireEvent.click(screen.getByRole('button', { name: /Generate SQL Query/i }))
        expect(await screen.findByRole('alert')).toHaveTextContent('The request could not be completed. Try again later.')
        expect(screen.queryByText('Generated Output')).not.toBeInTheDocument()
        expect(screen.queryByText('/etc/passwd')).not.toBeInTheDocument()
    })
})
