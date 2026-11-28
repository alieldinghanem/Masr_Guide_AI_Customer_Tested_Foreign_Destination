import React from 'react'
import { expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import PhotoHelper from '../components/PhotoHelper'
import VisitFacts from '../components/VisitFacts'
import App from '../App'
import { mockApi } from './fixtures'

it('requires an image and provider consent before sending a photo', async () => {
  const fetch = vi.fn(); vi.stubGlobal('fetch', fetch)
  const user = userEvent.setup(); render(<PhotoHelper />)
  await user.click(screen.getByRole('button', { name: 'Compare a product price by photo' }))
  expect(screen.getByRole('button', { name: 'Analyze and compare' })).toBeDisabled()
  await user.click(screen.getByRole('checkbox'))
  expect(screen.getByRole('button', { name: 'Analyze and compare' })).toBeDisabled()
  expect(fetch).not.toHaveBeenCalled()
})

it('photo upload can show an honest no-estimate result and remove it', async () => {
  vi.stubGlobal('createImageBitmap', vi.fn(async () => ({ width: 100, height: 100, close: vi.fn() })))
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({ drawImage: vi.fn() })
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockReturnValue('data:image/jpeg;base64,encoded-photo')
  const fetch = vi.fn(async () => ({ ok: true, json: async () => ({ observation: { title: 'Papyrus print', confidence: 'high' }, estimate: null, references: [], message: 'Not enough matching references.' }) }))
  vi.stubGlobal('fetch', fetch)
  const user = userEvent.setup(); render(<PhotoHelper />)
  await user.click(screen.getByRole('button', { name: 'Compare a product price by photo' }))
  await user.upload(screen.getByLabelText('Product photo'), new File(['bytes'], 'product.jpg', { type: 'image/jpeg' }))
  await user.type(screen.getByLabelText('City'), 'Cairo')
  await user.click(screen.getByRole('checkbox'))
  await user.click(screen.getByRole('button', { name: 'Analyze and compare' }))
  expect(await screen.findByText('Not enough matching references.')).toBeInTheDocument()
  expect(JSON.parse(fetch.mock.calls[0][1].body).provider_consent).toBe(true)
  await user.click(screen.getByRole('button', { name: 'Remove photo and result' }))
  expect(screen.queryByAltText('Product photo preview')).not.toBeInTheDocument()
  expect(screen.queryByText('Papyrus print')).not.toBeInTheDocument()
  expect(JSON.stringify(sessionStorage) + JSON.stringify(localStorage)).not.toContain('encoded-photo')
})

it('uses the official museum ticket link and labels duration as approximate', () => {
  render(<VisitFacts place={{ id: 'grand-egyptian-museum', visit_minutes: 180, family_friendly: true }} />)
  expect(screen.getByRole('link', { name: 'Official ticketing website' })).toHaveAttribute('href', 'https://tickets.gem.eg/')
  expect(screen.getByText('180 minutes, approximately')).toBeInTheDocument()
})

it('takes a photo or attaches a file, waits for consent, and keeps image bytes out of saved chat data', async () => {
  vi.stubGlobal('createImageBitmap', vi.fn(async () => ({ width: 100, height: 100, close: vi.fn() })))
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({ drawImage: vi.fn() })
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockReturnValue('data:image/jpeg;base64,safe-fixture-bytes')
  const calls = mockApi({ photoChat: { answer: 'دي لوحة إرشادات للمتحف.', mode: 'gemini-photo' } })
  localStorage.setItem('masr-guide-lang', 'en')
  window.location.hash = '#/guide'
  const user = userEvent.setup()
  render(<App />)
  await user.click(await screen.findByRole('button', { name: 'Attach a photo', exact: true }))
  expect(screen.getByRole('button', { name: 'Take a photo' })).toBeEnabled()
  expect(screen.getByLabelText('Camera photo')).toHaveAttribute('capture', 'environment')
  await user.upload(screen.getByLabelText('Photo from device'), new File(['bytes'], 'museum.png', { type: 'image/png' }))
  expect(await screen.findByAltText('Attached photo preview')).toBeInTheDocument()
  const send = screen.getByRole('button', { name: 'Send message' })
  await user.type(screen.getByLabelText('Ask the tour guide'), 'مكتوب إيه هنا؟')
  expect(send).toBeDisabled()
  expect(calls.some(call => call.path === '/photo-helper/ask')).toBe(false)
  await user.click(screen.getByRole('checkbox', { name: /Google Gemini/ }))
  await user.click(send)
  expect(await screen.findByText('دي لوحة إرشادات للمتحف.')).toBeInTheDocument()
  expect(screen.getByAltText('Sent photo')).toBeInTheDocument()
  expect(calls.find(call => call.path === '/photo-helper/ask')?.body).toEqual({
    image_base64: 'safe-fixture-bytes', provider_consent: true, question: 'مكتوب إيه هنا؟', language: 'Arabic',
  })
  expect(sessionStorage.getItem('masr-guide-chat-session-v7')).toContain('دي لوحة إرشادات للمتحف.')
  expect(sessionStorage.getItem('masr-guide-chat-session-v7')).not.toContain('safe-fixture-bytes')
})

it('keeps the draft photo available when image analysis is offline', async () => {
  vi.stubGlobal('createImageBitmap', vi.fn(async () => ({ width: 100, height: 100, close: vi.fn() })))
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({ drawImage: vi.fn() })
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockReturnValue('data:image/jpeg;base64,unavailable-fixture')
  const calls = mockApi()
  localStorage.setItem('masr-guide-lang', 'en')
  window.location.hash = '#/guide'
  const user = userEvent.setup()
  render(<App />)
  await user.click(await screen.findByRole('button', { name: 'Attach a photo', exact: true }))
  await user.upload(screen.getByLabelText('Photo from device'), new File(['bytes'], 'museum.png', { type: 'image/png' }))
  await user.click(await screen.findByRole('checkbox', { name: /Google Gemini/ }))
  await user.click(screen.getByRole('button', { name: 'Send message' }))
  expect(await screen.findByText('The guide cannot analyze photos right now.')).toBeInTheDocument()
  expect(screen.getByAltText('Attached photo preview')).toBeInTheDocument()
  expect(screen.queryByAltText('Sent photo')).not.toBeInTheDocument()
  expect(calls.some(call => call.path === '/consult')).toBe(false)
  await user.click(screen.getByRole('button', { name: 'Remove attachment' }))
  expect(screen.getByRole('button', { name: 'Send message' })).toBeDisabled()
})
