import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import appSource from '../App.tsx?raw'
import { AnalysisResults } from '../components/AnalysisResults'
import { GeneratorResults } from '../components/GeneratorResults'

describe('frontend surface and output encoding', () => {
    it('declares only the public landing, optimizer, and generator routes', () => {
        expect(appSource).toContain('path="/"')
        expect(appSource).toContain('path="/optimizer"')
        expect(appSource).toContain('path="/generator"')
        expect(appSource).not.toMatch(/path="\/admin"/)
        expect(appSource).not.toMatch(/path="\/checkout"/)
        expect(appSource).not.toMatch(/path="\/login"/)
    })

    it('renders provider text as text instead of HTML', () => {
        const markup = '<img src=x onerror="alert(1)" /><script>document.cookie="x"</script>'
        render(
            <AnalysisResults
                result={{
                    original_query: 'SELECT 1',
                    explanation: markup,
                    suggestions: [{ title: markup, description: markup, impact: 'Low', sql_snippet: markup }],
                    execution_plan: { node_type: 'Seq Scan' },
                    optimized_query: 'SELECT 1',
                    analysis_source: 'demo',
                    plan_origin: 'synthetic',
                    performance_measured: false,
                }}
            />,
        )
        expect(screen.getAllByText(markup).length).toBeGreaterThan(0)
        expect(document.querySelector('script')).toBeNull()
        expect(document.querySelector('img[src="x"]')).toBeNull()
    })

    it('does not execute HTML inside a generated explanation', () => {
        const markup = '<a href="javascript:alert(1)">click</a>'
        render(
            <GeneratorResults
                result={{ query: 'SELECT id FROM users', explanation: markup }}
            />,
        )
        expect(screen.getByText(markup)).toBeInTheDocument()
        expect(document.querySelector('a[href^="javascript"]')).toBeNull()
    })
})
