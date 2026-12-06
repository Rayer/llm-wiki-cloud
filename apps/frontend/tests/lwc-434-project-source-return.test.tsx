import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  getProjectLLMBinding: vi.fn(),
  listLLMProfiles: vi.fn(),
  saveProjectLLMBinding: vi.fn(),
}));

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api')>('@/lib/api');
  return {
    ...actual,
    getProjectLLMBinding: mocks.getProjectLLMBinding,
    listLLMProfiles: mocks.listLLMProfiles,
    saveProjectLLMBinding: mocks.saveProjectLLMBinding,
  };
});

// The optional notice shares the inline control's label in production. Keep its
// action distinct so these return-flow tests exercise onAddProfile only.
vi.mock('@/components/SharedServiceNotice', () => ({
  SharedServiceNotice: ({ onManageProviders }: { onManageProviders?: () => void }) => (
    <button type="button" onClick={onManageProviders}>Manage providers from shared notice</button>
  ),
}));

import { ProjectLLMSourcePanel } from '@/components/ProjectLLMSourcePanel';
import type { LLMProfile } from '@/lib/api';

const createdProfile: LLMProfile = {
  id: 'created-profile',
  name: 'New BYOK profile',
  provider: 'custom',
  protocol: 'openai_chat_completions',
  endpoint: 'https://fixture.example/v1',
  models: { fast: 'fixture-model', heavy: 'fixture-model' },
  model: 'fixture-model',
  revision: 1,
  secret_configured: true,
};

beforeEach(() => {
  localStorage.setItem('locale', 'en');
  mocks.getProjectLLMBinding.mockReset().mockResolvedValue({ source: 'shared', revision: 1 });
  mocks.listLLMProfiles.mockReset().mockResolvedValue([]);
  mocks.saveProjectLLMBinding.mockReset().mockResolvedValue({ source: 'personal', profile_id: createdProfile.id, revision: 2 });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('LWC-434 Project BYOK return flow', () => {
  it('selects the returned profile in the unsaved Project draft, then saves only on explicit action', async () => {
    const onAddProfile = vi.fn();
    const onManageProviders = vi.fn();
    const view = render(
      <ProjectLLMSourcePanel projectId="project-a" ownerId="owner-a" sessionEpoch={1} onAddProfile={onAddProfile} onManageProviders={onManageProviders} />,
    );
    await screen.findByRole('combobox', { name: 'Service source' });

    fireEvent.change(screen.getByRole('combobox', { name: 'Service source' }), { target: { value: 'personal' } });
    fireEvent.click(screen.getByRole('button', { name: 'Open LLM Provider' }));
    expect(onAddProfile).toHaveBeenCalledOnce();
    expect(onManageProviders).not.toHaveBeenCalled();

    view.rerender(
      <ProjectLLMSourcePanel
        projectId="project-a"
        ownerId="owner-a"
        sessionEpoch={1}
        onAddProfile={onAddProfile}
        onManageProviders={onManageProviders}
        newlyCreatedProfile={createdProfile}
      />,
    );

    await waitFor(() => {
      expect((screen.getByRole('combobox', { name: 'Custom LLM provider' }) as HTMLSelectElement).value).toBe(createdProfile.id);
    });
    expect(mocks.saveProjectLLMBinding).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Save LLM Provider settings' }));
    await waitFor(() => expect(mocks.saveProjectLLMBinding).toHaveBeenCalledWith('project-a', {
      source: 'personal', profile_id: createdProfile.id, revision: 1,
    }));
  });

  it('selects a newly returned provider over an existing draft and keeps cancellation unsaved', async () => {
    const existingProfile: LLMProfile = { ...createdProfile, id: 'existing-profile', name: 'Existing provider' };
    const onAddProfile = vi.fn();
    const onManageProviders = vi.fn();
    mocks.getProjectLLMBinding.mockResolvedValue({ source: 'shared', revision: 4 });
    mocks.listLLMProfiles.mockResolvedValue([existingProfile]);
    const view = render(
      <ProjectLLMSourcePanel
        projectId="project-a"
        ownerId="owner-a"
        sessionEpoch={1}
        onAddProfile={onAddProfile}
        onManageProviders={onManageProviders}
      />,
    );
    await screen.findByRole('combobox', { name: 'Service source' });

    fireEvent.change(screen.getByRole('combobox', { name: 'Service source' }), { target: { value: 'personal' } });
    fireEvent.change(screen.getByRole('combobox', { name: 'Custom LLM provider' }), { target: { value: existingProfile.id } });
    fireEvent.click(screen.getByRole('button', { name: 'Open LLM Provider' }));
    expect(onAddProfile).toHaveBeenCalledOnce();
    expect(onManageProviders).not.toHaveBeenCalled();
    view.rerender(
      <ProjectLLMSourcePanel
        projectId="project-a"
        ownerId="owner-a"
        sessionEpoch={1}
        newlyCreatedProfile={createdProfile}
      />,
    );

    await waitFor(() => {
      expect((screen.getByRole('combobox', { name: 'Custom LLM provider' }) as HTMLSelectElement).value).toBe(createdProfile.id);
    });
    expect(mocks.saveProjectLLMBinding).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel changes' }));
    expect((screen.getByRole('combobox', { name: 'Service source' }) as HTMLSelectElement).value).toBe('shared');
    expect(mocks.saveProjectLLMBinding).not.toHaveBeenCalled();
  });
});
